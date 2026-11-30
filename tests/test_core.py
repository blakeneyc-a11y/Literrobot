"""Watchdog logic against a fake robot. Run: python tests/test_core.py"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pylitterbot.enums import LitterBoxStatus as S  # noqa: E402
from litterwatch.core import Settings, Watchdog  # noqa: E402


class FakeRobot:
    """Sticks with OTF until it has been powered on `fixes_needed` times."""
    name = "Test robot"
    is_online = True
    waste_drawer_level = 40
    cycle_count = 12
    cycle_capacity = 30
    clean_cycle_wait_time_minutes = 7
    night_light_mode_enabled = True
    panel_lock_enabled = False
    is_drawer_full_indicator_triggered = False
    cycles_after_drawer_full = 0

    def __init__(self, fixes_needed):
        self.status = S.OVER_TORQUE_FAULT
        self.fixes_needed = fixes_needed
        self.power_ons = 0
        self.cleans = 0

    @property
    def status_code(self):
        return self.status.value

    async def refresh(self):
        pass

    async def set_power_status(self, on):
        if not on:
            self.status = S.OFF
        else:
            self.power_ons += 1
            self.status = S.READY if self.power_ons >= self.fixes_needed else S.OVER_TORQUE_FAULT

    async def start_cleaning(self):
        self.cleans += 1
        self.status = S.CLEAN_CYCLE


async def nosleep(_):
    pass


def make(fixes_needed, **settings):
    notes = []
    wd = Watchdog(Settings(email="x@example.com", **settings), lambda e: "pw",
                  mac_notify=lambda t, m: notes.append((t, m)), sleep=nosleep)
    wd.robot = FakeRobot(fixes_needed)
    return wd, notes


async def main():
    # Fixed on the third restart.
    wd, notes = make(3)
    await wd.check()
    assert wd.robot.power_ons == 3, wd.robot.power_ons
    assert wd.phase == "ok" and wd.last_fix["ok"] and wd.last_fix["restarts"] == 3
    assert notes == [("Litter-Robot fixed", "Clean cycle finished after 3 restarts.")], notes

    # Never fixed: stops at the limit, notifies, and doesn't try again while still stuck.
    wd, notes = make(99, max_restarts=4)
    await wd.check()
    assert wd.robot.power_ons == 4 and wd.phase == "gaveup" and wd.gave_up
    assert notes[0][0] == "Litter-Robot needs you", notes
    await wd.check()
    assert wd.robot.power_ons == 4, "retried after giving up"
    # Manual "try again" gets a fresh set of restarts.
    await wd.action("fix")
    assert wd.robot.power_ons == 8 and wd.phase == "gaveup"

    # Daily cap (what happened on 30 Nov: 15 restarts overnight, 5 in the morning, then stopped).
    wd, notes = make(99, max_restarts=10, max_restarts_per_day=3)
    await wd.check()
    assert wd.robot.power_ons == 3 and wd.restarts_today == 3
    assert wd.phase == "gaveup" and "a day is the limit" in wd.message and "0 restarts" not in wd.message, wd.message
    assert "a day is the limit" in notes[-1][1], notes
    # ...already at the limit: it says so, rather than "Still stuck after 0 restarts".
    wd.gave_up = False
    await wd.check()
    assert wd.robot.power_ons == 3 and wd.message.startswith("Stopped:"), wd.message
    # Try again (you asked) is not blocked by the daily limit.
    await wd.action("fix")
    assert wd.robot.power_ons == 13 and wd.restarts_today == 13, wd.robot.power_ons
    # At midnight the count resets and automatic restarts resume.
    wd, notes = make(2, max_restarts=10, max_restarts_per_day=1)
    await wd.check()
    assert wd.gave_up and wd.gave_up_reason == "daily"
    wd.day = "2000-01-01"
    await wd.check()
    assert not wd.gave_up and wd.phase == "ok" and wd.robot.power_ons == 2, (wd.phase, wd.robot.power_ons)

    # The daily count survives quitting and reopening the app.
    import tempfile
    state = Path(tempfile.mkdtemp()) / "state.json"
    wd = Watchdog(Settings(email="x", max_restarts_per_day=5), lambda e: "pw", sleep=nosleep, state_path=state)
    wd.robot = FakeRobot(3)
    await wd.check()
    again = Watchdog(Settings(email="x"), lambda e: "pw", sleep=nosleep, state_path=state)
    assert again.restarts_today == 3, again.restarts_today

    # The robot's own drawer-full sensor is reported, and notified when it trips.
    wd, notes = make(1)
    await wd.check()
    wd.robot.is_drawer_full_indicator_triggered = True
    wd.robot.cycles_after_drawer_full = 75
    await wd.check()
    assert "drawer sensor" in wd.message, wd.message
    assert any("drawer sensor" in n[1] for n in notes), notes
    snap = wd.snapshot()["robot"]
    assert snap["drawerFull"] is True and snap["cyclesAfterFull"] == 75

    # Auto-fix off: reports stuck, does nothing.
    wd, notes = make(1, auto_fix=False)
    await wd.check()
    assert wd.robot.power_ons == 0 and wd.phase == "stuck"

    # Fault type not selected: left alone.
    wd, notes = make(1, fix_codes=["DPF"])
    await wd.check()
    assert wd.robot.power_ons == 0

    # Actions and snapshot.
    wd, notes = make(1)
    await wd.check()
    await wd.action("clean")
    assert wd.robot.cleans == 1 and wd.phase == "cleaning"
    snap = wd.snapshot()
    assert snap["robot"]["name"] == "Test robot" and snap["robot"]["drawer"] == 40
    assert any(h["kind"] == "action" for h in snap["history"])

    # Settings are clamped and round-trip.
    s = Settings()
    s.update({"max_restarts": 500, "poll_seconds": 1, "fix_codes": ["OTF", "PD"], "ntfy_topic": " abc "})
    assert s.max_restarts == 30 and s.poll_seconds == 15 and s.fix_codes == ["OTF"] and s.ntfy_topic == "abc"
    # Sign-in works but no Litter-Robot 3: the message says why.
    import logging
    import litterwatch.core as core

    class LitterRobot4:
        name = "Upstairs"

    def fake_account(robots, error=None):
        class A:
            def __init__(self):
                self.robots = []
            async def connect(self, **kw):
                if error:
                    logging.getLogger("pylitterbot.account").error(error)
                self.robots = robots
            def get_robots(self, cls):
                return [r for r in self.robots if isinstance(r, cls)]
            async def disconnect(self):
                pass
        return A

    real = core.Account
    try:
        cases = [
            (fake_account([LitterRobot4()]), "Found a Litter-Robot 4 (Upstairs)"),
            (fake_account([], "Failed to fetch LitterRobot3: 403, message='Forbidden'"), "wouldn't list your robots: Failed to fetch"),
            (fake_account([]), "lists no robots on this account"),
            (fake_account([], "Failed to fetch LitterRobot3: Cannot connect to host x ssl:True "
                              "[SSLCertVerificationError: (1, '[SSL: CERTIFICATE_VERIFY_FAILED] ...')]"),
             "failed its certificate check"),
        ]
        for acct, want in cases:
            core.Account = acct
            wd = Watchdog(Settings(email="x@example.com"), lambda e: "pw", sleep=nosleep)
            assert await wd.connect() is False
            assert wd.phase == "error" and want in wd.message, wd.message
            assert wd.history and want in wd.history[0]["text"]
    finally:
        core.Account = real

    print("core tests passed")


asyncio.run(main())
