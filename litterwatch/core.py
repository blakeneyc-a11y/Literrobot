"""The watchdog: talks to Whisker's cloud and restarts the robot when it sticks.

No UI code here. The app calls `snapshot()` for the state to draw and the
async methods for actions; everything runs on one asyncio loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Callable

from pylitterbot import Account, LitterRobot3
from pylitterbot.enums import LitterBoxStatus as S
from pylitterbot.exceptions import LitterRobotLoginException

log = logging.getLogger("litterwatch")

# Faults the user may choose to auto-fix. Pinch detect and cat sensor faults are
# deliberately absent: those mean something (or someone) is in the way.
FIXABLE = {
    "OTF": "Over-torque fault",
    "DPF": "Dump position fault",
    "HPF": "Home position fault",
    "DHF": "Dump and home position fault",
}
CLEANING = {S.CLEAN_CYCLE, S.POWER_UP, S.EMPTY_CYCLE}
DONE = {S.READY, S.CLEAN_CYCLE_COMPLETE, S.DRAWER_FULL_1, S.DRAWER_FULL_2, S.DRAWER_FULL}
DRAWER_FULL = {S.DRAWER_FULL, S.STARTUP_DRAWER_FULL}


class _Collect(logging.Handler):
    """Keeps pylitterbot's error messages (and skipped robots) from one sign-in."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        text = record.getMessage()
        if record.levelno >= logging.ERROR or "skipping robot" in text:
            self.lines.append(text)


def _model(robot) -> str:
    name = type(robot).__name__
    return {"LitterRobot4": "a Litter-Robot 4", "LitterRobot5": "a Litter-Robot 5",
            "FeederRobot": "a Feeder-Robot"}.get(name, name)


@dataclass
class Settings:
    email: str = ""
    auto_fix: bool = True
    fix_codes: list[str] = field(default_factory=lambda: ["OTF"])
    max_restarts: int = 8           # per stuck cycle
    max_restarts_per_day: int = 20
    off_seconds: int = 10           # how long it stays off before turning back on
    cycle_timeout_min: int = 10     # how long to wait for a cycle after a restart
    poll_seconds: int = 60
    mac_notifications: bool = True
    ntfy_topic: str = ""
    notify_fixed: bool = True       # cycle completed after restarts
    notify_gave_up: bool = True
    notify_drawer_full: bool = True
    keep_awake: bool = False
    auto_update_check: bool = True
    widget_enabled: bool = True
    widget_size: str = "medium"     # small | medium
    widget_x: int = -1              # bottom-left corner on screen; -1 = top right of the main screen
    widget_y: int = -1

    @classmethod
    def load(cls, path: Path) -> "Settings":
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return cls()
        known = {f.name for f in fields(cls)}
        s = cls(**{k: v for k, v in data.items() if k in known})
        s.clamp()
        return s

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2))

    def update(self, data: dict) -> None:
        for f in fields(self):
            if f.name in data:
                setattr(self, f.name, type(getattr(self, f.name))(data[f.name]))
        self.clamp()

    def clamp(self) -> None:
        self.max_restarts = max(1, min(30, int(self.max_restarts)))
        self.max_restarts_per_day = max(1, min(100, int(self.max_restarts_per_day)))
        self.off_seconds = max(3, min(120, int(self.off_seconds)))
        self.cycle_timeout_min = max(2, min(30, int(self.cycle_timeout_min)))
        self.poll_seconds = max(15, min(900, int(self.poll_seconds)))
        self.fix_codes = [c for c in self.fix_codes if c in FIXABLE]
        self.ntfy_topic = self.ntfy_topic.strip()
        if self.widget_size not in ("small", "medium"):
            self.widget_size = "medium"


class Watchdog:
    def __init__(
        self,
        settings: Settings,
        get_password: Callable[[str], str | None],
        mac_notify: Callable[[str, str], None] | None = None,
        sleep: Callable[[float], "asyncio.Future"] | None = None,
        state_path: Path | None = None,
    ) -> None:
        self.settings = settings
        self.get_password = get_password
        self.mac_notify = mac_notify
        self._sleep_fn = sleep or asyncio.sleep
        self.account: Account | None = None
        self.robot: LitterRobot3 | None = None
        self.phase = "starting"     # starting|signin|connecting|ok|cleaning|stuck|fixing|gaveup|off|offline|error
        self.message = ""
        self.fix_attempt = 0
        self.last_check: float | None = None
        self.last_fix: dict | None = None
        self.day = time.strftime("%Y-%m-%d")
        self.restarts_today = 0
        self.state_path = state_path
        self._load_counter()
        self.gave_up_reason = "limit"     # limit (per stuck cycle) | daily
        self._last_dfi: bool | None = None
        self.gave_up = False
        self.history: deque[dict] = deque(maxlen=300)
        self.busy: str | None = None   # an action in progress, for the UI
        self._lock = asyncio.Lock()
        self._wake: asyncio.Event | None = None
        self._last_status: S | None = None
        self._failures = 0

    # ---------- state for the UI ----------

    def event(self, kind: str, text: str) -> None:
        log.info("[%s] %s", kind, text)
        self.history.appendleft({"t": time.time(), "kind": kind, "text": text})

    def snapshot(self) -> dict:
        r = self.robot
        robot = None
        if r is not None:
            robot = {
                "name": r.name,
                "code": r.status_code,
                "text": r.status.text,
                "online": r.is_online,
                "on": r.status != S.OFF,
                "drawer": round(r.waste_drawer_level),
                "drawerFull": r.is_drawer_full_indicator_triggered,
                "cyclesAfterFull": r.cycles_after_drawer_full,
                "cycles": r.cycle_count,
                "capacity": r.cycle_capacity,
                "waitTime": r.clean_cycle_wait_time_minutes,
                "nightLight": r.night_light_mode_enabled,
                "panelLock": r.panel_lock_enabled,
            }
        return {
            "phase": self.phase,
            "message": self.message,
            "fixAttempt": self.fix_attempt,
            "lastCheck": self.last_check,
            "lastFix": self.last_fix,
            "restartsToday": self.restarts_today,
            "busy": self.busy,
            "robot": robot,
            "history": list(self.history)[:100],
            "settings": asdict(self.settings),
            "fixable": FIXABLE,
        }

    def diagnostics(self) -> tuple[dict | None, list[str]]:
        """Raw robot data and the robots on the account, for bug reports. Call on the loop's thread."""
        data = dict(getattr(self.robot, "_data", {}) or {}) if self.robot is not None else None
        found = [f"{type(r).__name__} ({r.name})" for r in self.account.robots] if self.account else []
        return data, found

    # ---------- notifications ----------

    def notify(self, title: str, text: str) -> None:
        self.event("notify", f"{title}: {text}")
        if self.settings.mac_notifications and self.mac_notify:
            try:
                self.mac_notify(title, text)
            except Exception as e:
                log.warning("Mac notification failed: %s", e)
        if self.settings.ntfy_topic:
            threading.Thread(target=self._ntfy, args=(self.settings.ntfy_topic, title, text), daemon=True).start()

    @staticmethod
    def _ntfy(topic: str, title: str, text: str) -> None:
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{urllib.parse.quote(topic)}",
                data=text.encode(),
                headers={"Title": title, "Tags": "cat"},
            )
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            log.warning("ntfy failed: %s", e)

    # ---------- main loop ----------

    def wake(self) -> None:
        """Check again now (after sign-in or a settings change). Call on the loop's thread."""
        if self._wake:
            self._wake.set()

    async def _pause(self, seconds: float) -> None:
        assert self._wake is not None
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    async def connect(self) -> bool:
        email = self.settings.email
        password = self.get_password(email) if email else None
        if not email or not password:
            self.phase, self.message = "signin", ""
            return False
        self.phase, self.message = "connecting", "Signing in to Whisker"
        await self.disconnect()
        self.account = Account()
        # pylitterbot logs (rather than raises) failures to list robots; catch them to explain.
        problems = _Collect()
        pl_log = logging.getLogger("pylitterbot")
        pl_log.addHandler(problems)
        try:
            await self.account.connect(username=email, password=password, load_robots=True)
        finally:
            pl_log.removeHandler(problems)
        robots = self.account.get_robots(LitterRobot3)
        if not robots:
            others = [f"{_model(r)} ({r.name})" for r in self.account.robots]
            if others:
                msg = f"Found {', '.join(others)}, but LitterWatch only works with a Litter-Robot 3."
            elif problems.lines:
                detail = next((x for x in problems.lines if "LitterRobot3" in x), problems.lines[-1])
                if "CERTIFICATE_VERIFY_FAILED" in detail:
                    msg = ("Signed in, but the secure connection to Whisker failed its certificate check. "
                           "Please send a bug report.")
                else:
                    msg = f"Signed in, but Whisker wouldn't list your robots: {detail[:180]}"
            else:
                msg = ("Signed in, but Whisker lists no robots on this account. "
                       "Is the robot on someone else's Whisker account?")
            self.phase, self.message = "error", msg
            if msg != getattr(self, "_last_connect_msg", None):
                self.event("error", msg + "".join(f"\n{line}" for line in problems.lines))
                self._last_connect_msg = msg
            return False
        self.robot = robots[0]
        self.event("info", f"Connected to {self.robot.name}.")
        return True

    async def disconnect(self) -> None:
        if self.account:
            try:
                await self.account.disconnect()
            except Exception:
                pass
        self.account, self.robot = None, None

    async def reconnect(self) -> None:
        """Sign in again with the current settings (after the user signs in)."""
        async with self._lock:
            await self.disconnect()
            self.phase, self.message = "connecting", "Signing in to Whisker"
        self.wake()

    async def sign_out(self) -> None:
        async with self._lock:
            await self.disconnect()
            self.settings.email = ""
            self.phase, self.message = "signin", ""

    async def run(self) -> None:
        self._wake = asyncio.Event()
        while True:
            try:
                if self.robot is None and not await self.connect():
                    await self._pause(3600 if self.phase == "signin" else self.settings.poll_seconds)
                    continue
                await self.check()
                self._failures = 0
            except LitterRobotLoginException as e:
                await self.disconnect()
                self.phase, self.message = "signin", "Whisker didn't accept that email and password."
                self.event("error", f"Sign-in failed: {e}")
                await self._pause(3600)
                continue
            except Exception as e:
                self._failures += 1
                self.phase, self.message = "error", "Can't reach Whisker. Retrying."
                log.warning("check failed (%d): %s", self._failures, e)
                if self._failures >= 3:
                    await self.disconnect()
            await self._pause(self.settings.poll_seconds)

    async def check(self) -> None:
        async with self._lock:
            assert self.robot
            await self.robot.refresh()
            self.last_check = time.time()
            today = time.strftime("%Y-%m-%d")
            if today != self.day:
                self.day, self.restarts_today = today, 0
                self._save_counter()
                if self.gave_up and self.gave_up_reason == "daily":
                    self.gave_up = False
                    self.event("info", "New day: automatic restarts are back on.")
            dfi = self.robot.is_drawer_full_indicator_triggered
            if dfi and self._last_dfi is False and self.settings.notify_drawer_full:
                self.notify("Litter-Robot", "The drawer sensor says the waste drawer is full.")
            self._last_dfi = dfi
            st = self.robot.status
            if st != self._last_status:
                if self._last_status is not None:
                    self.event("status", st.text)
                if st in DRAWER_FULL and self.settings.notify_drawer_full:
                    self.notify("Litter-Robot", "The waste drawer is full.")
                self._last_status = st
            if not self._stuck(st):
                self.gave_up = False
            elif self.settings.auto_fix and not self.gave_up and self.robot.is_online:
                await self._fix()
                return
            self._set_phase()

    def _stuck(self, st: S) -> bool:
        return st.value in self.settings.fix_codes

    def _set_phase(self) -> None:
        r = self.robot
        assert r
        st = r.status
        self.fix_attempt = 0
        if not r.is_online:
            self.phase, self.message = "offline", "The robot isn't connected to the internet."
        elif st == S.OFF:
            self.phase, self.message = "off", "The robot is turned off."
        elif self._stuck(st) or st.value in FIXABLE:
            if self.gave_up:
                self.phase, self.message = "gaveup", self._gave_up_text()
            else:
                self.phase = "stuck"
                self.message = f"{st.text}." + ("" if self.settings.auto_fix else " Automatic fixing is off.")
        elif st in CLEANING:
            self.phase, self.message = "cleaning", "Clean cycle in progress."
        elif st in DONE:
            self.phase = "ok"
            if st == S.DRAWER_FULL or r.is_drawer_full_indicator_triggered:
                self.message = "Ready, but the drawer sensor says the drawer is full."
            else:
                self.message = "Ready."
        else:
            self.phase, self.message = "ok", f"{st.text}."

    def _gave_up_text(self) -> str:
        n = self.last_fix["restarts"] if self.last_fix else 0
        tries = f"{n} restart{'s' if n != 1 else ''}"
        if self.gave_up_reason == "daily":
            return (f"Stopped{' after ' + tries if n else ''}: {self.settings.max_restarts_per_day} automatic restarts "
                    "a day is the limit. It carries on at midnight, or press Try again.")
        return f"Still stuck after {tries}. Check the globe and the drawer, then press Try again."

    # ---------- daily restart count (kept on disk so quitting doesn't reset it) ----------

    def _load_counter(self) -> None:
        if not self.state_path:
            return
        try:
            data = json.loads(self.state_path.read_text())
            if data.get("day") == self.day:
                self.restarts_today = int(data.get("restarts_today", 0))
        except (OSError, ValueError):
            pass

    def _save_counter(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps({"day": self.day, "restarts_today": self.restarts_today}))
        except OSError as e:
            log.warning("couldn't save the restart count: %s", e)

    # ---------- fixing ----------

    async def _wait_for(self, want: set[S], timeout: float, every: float = 10) -> S:
        assert self.robot
        end = time.monotonic() + timeout
        while True:
            await self.robot.refresh()
            st = self.robot.status
            if st in want or self._stuck(st) or time.monotonic() >= end:
                return st
            await self._sleep_fn(every)

    async def _power_cycle(self) -> S:
        assert self.robot
        await self.robot.set_power_status(False)
        await self._wait_for({S.OFF}, timeout=60, every=5)
        await self._sleep_fn(self.settings.off_seconds)
        await self.robot.set_power_status(True)
        await self._sleep_fn(30)  # let it power up and start moving before judging it
        return await self._wait_for(DONE, timeout=self.settings.cycle_timeout_min * 60)

    async def _fix(self, manual: bool = False) -> None:
        """Restart until the cycle completes, a limit is reached, or it ends up somewhere unexpected."""
        assert self.robot
        st = self.robot.status
        self.event("fault", f"{st.text}. " + ("Restarting (you asked)." if manual else "Restarting automatically."))
        restarts = 0
        daily_limit_hit = False
        while (self._stuck(st) or (manual and restarts == 0)) and restarts < self.settings.max_restarts:
            # The daily limit reins in automatic restarts; a restart you ask for always goes ahead.
            if not manual and self.restarts_today >= self.settings.max_restarts_per_day:
                self.event("info", f"Daily limit of {self.settings.max_restarts_per_day} automatic restarts reached. "
                                   "Automatic restarts carry on at midnight.")
                daily_limit_hit = True
                break
            restarts += 1
            self.restarts_today += 1
            self._save_counter()
            self.fix_attempt = restarts
            self.phase = "fixing"
            self.message = f"Restarting: attempt {restarts} of {self.settings.max_restarts}."
            st = await self._power_cycle()
            self.event("restart", f"Restart {restarts}: {st.text}.")
        self.last_check = time.time()
        self.last_fix = {"t": time.time(), "restarts": restarts, "ok": st in DONE}
        self._last_status = st
        if st in DONE:
            self.gave_up = False
            if restarts and self.settings.notify_fixed:
                self.notify("Litter-Robot fixed", f"Clean cycle finished after {restarts} restart{'s' if restarts != 1 else ''}.")
        elif self._stuck(st):
            self.gave_up = True
            self.gave_up_reason = "daily" if daily_limit_hit else "limit"
            if self.settings.notify_gave_up:
                self.notify("Litter-Robot needs you", self._gave_up_text())
        else:
            self.event("info", f"After {restarts} restart(s) it reports: {st.text}.")
        self._set_phase()

    # ---------- actions from the UI ----------

    async def action(self, name: str, value=None) -> None:
        if self.robot is None:
            return
        self.busy = name
        try:
            async with self._lock:
                r = self.robot
                if name == "fix":
                    self.gave_up = False
                    await r.refresh()
                    await self._fix(manual=True)
                elif name == "clean":
                    await r.start_cleaning()
                    self.event("action", "Started a clean cycle.")
                elif name == "power":
                    await r.set_power_status(bool(value))
                    self.event("action", "Turned the robot " + ("on." if value else "off."))
                elif name == "waitTime":
                    await r.set_wait_time(int(value))
                    self.event("action", f"Clean delay set to {int(value)} minutes.")
                elif name == "nightLight":
                    await r.set_night_light(bool(value))
                    self.event("action", "Night light " + ("on." if value else "off."))
                elif name == "panelLock":
                    await r.set_panel_lockout(bool(value))
                    self.event("action", "Panel lock " + ("on." if value else "off."))
                elif name == "resetDrawer":
                    await r.reset_waste_drawer()
                    self.event("action", "Drawer gauge reset.")
                await self._sleep_fn(2)
                await r.refresh()
                self.last_check = time.time()
                if name != "fix":
                    self._last_status = r.status
                    self._set_phase()
        except Exception as e:
            self.event("error", f"Couldn't do that: {e}")
        finally:
            self.busy = None
