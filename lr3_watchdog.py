# /// script
# requires-python = ">=3.11"
# dependencies = ["pylitterbot==2025.9.0"]
# ///
"""Litter-Robot 3 watchdog.

Watches the robot through Whisker's cloud. When it stops with an Over Torque
Fault (OTF), it turns the robot off and on again, waits for the clean cycle,
and repeats until the cycle completes or a retry limit is reached. Sends a
notification when it gives up, and when a cycle finally completes after retries.

Credentials come from the macOS Keychain (see README.md).
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
import urllib.request

from pylitterbot import Account, LitterRobot3
from pylitterbot.enums import LitterBoxStatus as S

# --- Settings (override with environment variables in the launchd plist) ---
EMAIL = os.environ.get("LR_EMAIL", "")
KEYCHAIN_SERVICE = os.environ.get("LR_KEYCHAIN_SERVICE", "litter-robot-watchdog")
NTFY_TOPIC = os.environ.get("LR_NTFY_TOPIC", "")  # blank = no phone notifications
POLL_SECONDS = int(os.environ.get("LR_POLL_SECONDS", "60"))
MAX_RESTARTS = int(os.environ.get("LR_MAX_RESTARTS", "8"))  # per stuck cycle
MAX_RESTARTS_PER_DAY = int(os.environ.get("LR_MAX_RESTARTS_PER_DAY", "20"))
CYCLE_TIMEOUT = int(os.environ.get("LR_CYCLE_TIMEOUT", "600"))  # seconds to wait for a cycle
DRY_RUN = os.environ.get("LR_DRY_RUN", "") == "1"  # log what it would do, send no commands

# Statuses that mean "stuck, power-cycle it". Add others (e.g. DPF, HPF) if they turn up.
STUCK = {S.OVER_TORQUE_FAULT}
# Statuses that mean the cycle got through.
DONE = {S.READY, S.CLEAN_CYCLE_COMPLETE, S.DRAWER_FULL_1, S.DRAWER_FULL_2, S.DRAWER_FULL}

log = logging.getLogger("lr3")


def keychain_password() -> str:
    out = subprocess.run(
        ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", EMAIL, "-w"],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        sys.exit(f"No Keychain entry for service '{KEYCHAIN_SERVICE}', account '{EMAIL}'.")
    return out.stdout.strip()


def notify(title: str, message: str) -> None:
    log.info("NOTIFY %s: %s", title, message)
    if NTFY_TOPIC:
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{NTFY_TOPIC}", data=message.encode(), headers={"Title": title}
            )
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:  # never let a notification failure stop the watchdog
            log.warning("ntfy failed: %s", e)
    subprocess.run(
        ["osascript", "-e", f'display notification "{message}" with title "{title}"'],
        capture_output=True,
    )


async def wait_for(robot: LitterRobot3, statuses: set[S], timeout: int, every: int = 10) -> S:
    """Poll until the robot reports one of `statuses` (or anything stuck), or time runs out."""
    end = time.monotonic() + timeout
    while True:
        await robot.refresh()
        st = robot.status
        if st in statuses or st in STUCK or time.monotonic() >= end:
            return st
        await asyncio.sleep(every)


async def power_cycle(robot: LitterRobot3) -> S:
    """Off, wait until it reports off, on, then wait for the cycle to finish or stick again."""
    if DRY_RUN:
        log.info("DRY RUN: would power off and on")
        return robot.status
    await robot.set_power_status(False)
    await wait_for(robot, {S.OFF}, timeout=60, every=5)
    await asyncio.sleep(5)
    await robot.set_power_status(True)
    await asyncio.sleep(30)  # let it power up and start moving before judging it
    return await wait_for(robot, DONE, timeout=CYCLE_TIMEOUT)


async def main() -> None:
    if not EMAIL:
        sys.exit("Set LR_EMAIL.")
    account = Account()
    await account.connect(username=EMAIL, password=keychain_password(), load_robots=True)
    robots = account.get_robots(LitterRobot3)
    if not robots:
        sys.exit("No Litter-Robot 3 on this account.")
    robot = robots[0]
    log.info("Watching %s (status %s)%s", robot.name, robot.status_code, " [dry run]" if DRY_RUN else "")

    day, today_count = time.strftime("%Y-%m-%d"), 0
    try:
        while True:
            try:
                await robot.refresh()
            except Exception as e:
                log.warning("refresh failed: %s", e)
                await asyncio.sleep(POLL_SECONDS)
                continue

            if time.strftime("%Y-%m-%d") != day:
                day, today_count = time.strftime("%Y-%m-%d"), 0

            if robot.status in STUCK and robot.is_online:
                log.info("Stuck: %s", robot.status.text)
                restarts, st = 0, robot.status
                while st in STUCK and restarts < MAX_RESTARTS and today_count < MAX_RESTARTS_PER_DAY:
                    restarts += 1
                    today_count += 1
                    log.info("Restart %d/%d", restarts, MAX_RESTARTS)
                    st = await power_cycle(robot)
                    log.info("After restart %d: %s", restarts, st.text)
                    if DRY_RUN:
                        break

                if st in DONE:
                    notify("Litter-Robot", f"Clean cycle finished after {restarts} restart(s).")
                elif st in STUCK:
                    notify(
                        "Litter-Robot needs you",
                        f"Still stuck ({st.text}) after {restarts} restart(s). Gave up; "
                        "turn it off and on yourself once it's checked.",
                    )
                    # Don't touch it again until the status changes (i.e. someone has dealt with it).
                    while robot.status in STUCK:
                        await asyncio.sleep(POLL_SECONDS)
                        await robot.refresh()
                else:
                    notify("Litter-Robot", f"After {restarts} restart(s) it reports: {st.text}.")

            await asyncio.sleep(POLL_SECONDS)
    finally:
        await account.disconnect()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    asyncio.run(main())
