# LitterWatch

A menu bar app for the Litter-Robot 3. When the robot stops with an over-torque fault, LitterWatch turns it off and
on again until the clean cycle finishes, and tells you if it can't.

It also shows the robot's status and drawer level, starts a clean, and changes the clean delay, night light and
panel lock.

Not made by or affiliated with Whisker. It uses the same cloud service as the Whisker app, through the open-source
[pylitterbot](https://github.com/natekspencer/pylitterbot) library.

## Install

1. Download `LitterWatch.zip` from the [latest release](../../releases/latest) and unzip it.
2. Drag **LitterWatch** into Applications and open it.
3. macOS will say it can't check the app for malicious software (it isn't signed with a paid Apple developer
   certificate). Click **Done**, then open **System Settings → Privacy & Security**, scroll down and click
   **Open Anyway** next to LitterWatch. You only do this once.
4. A paw appears in the menu bar and the sign-in panel opens. Sign in with your Whisker account.

The build is for Apple Silicon Macs (M1 and later), macOS 12 or newer.

## Using it

- **Click the paw** for status, controls, activity and settings. **Right-click** it to quit.
- The paw changes while it's restarting the robot (circling arrows) and when it needs you (a warning triangle).
- **Status:** what the robot is doing, Clean now, Turn on/off, drawer level, clean delay, night light, panel lock,
  reset drawer gauge.
- **Activity:** every fault, restart, notification and change, by day.
- **Settings:** which faults to fix, how many restarts per stuck cycle and per day, how long it stays off, how long
  to wait for a cycle, how often to check; notifications on the Mac and on your iPhone; open at login; keep the Mac
  awake; sign out.

### Desktop widget

A card on the desktop, behind your windows, showing the robot's status, drawer level, cycles and restarts today,
with Clean now (and Restart or Try again when it's stuck). Drag it anywhere; click it to open LitterWatch. Settings →
Desktop widget turns it on or off, switches between Small and Medium, and moves it back to the top right. It's
LitterWatch's own window, not an Apple widget, so it isn't in the Edit Widgets gallery.

### iPhone notifications

Install the free [ntfy](https://apps.apple.com/app/ntfy/id1625396347) app. In LitterWatch's Settings, click
**New** to make a private topic name, then subscribe to the same name in ntfy and click **Test**. Anyone who knows
the topic name can read the messages, so keep it to yourself.

### Updates

LitterWatch checks for a new version every 6 hours (Settings → Updates; you can turn that off or click **Check
now**). When there is one, a banner appears on the Status tab: click **Update**. It downloads the new version from
this repository's releases, checks it (checksum, that it's LitterWatch, that it's newer, its code signature),
replaces itself and reopens. LitterWatch has to be in a folder you can write to, such as Applications.

### Reporting a problem

Settings → Help → **Copy** next to Bug report. That copies a report to the clipboard: app and macOS versions, what
LitterWatch is doing, the raw data Whisker sends about the robot, recent activity and the last 400 lines of the log.
Your email, password, ntfy topic, the robot's serial number and account IDs are taken out. Add a line at the top
saying what went wrong, and paste it to whoever is fixing it. A copy is kept in `~/Library/Logs/LitterWatch reports`.
When LitterWatch can't connect or has given up, the same button is on the Status tab.

## Run it without the Mac (server)

`litterwatch/server.py` runs the same watchdog on a Linux server, with the same interface as a web page behind a
password, so it keeps working when the Mac is off. [server/ORACLE.md](server/ORACLE.md) is a step-by-step guide for
Oracle Cloud's free tier; `server/install.sh` sets up any Ubuntu 24.04 machine in one command (systemd service,
Caddy for HTTPS, firewall). Only one copy should fix the robot: turn off automatic fixing in the Mac app if the
server is running.

## Limits

- LitterWatch only works while the Mac is awake. Turn on **Keep the Mac awake** in Settings, or use a Mac that
  doesn't sleep. A MacBook with the lid shut sleeps regardless.
- Restarting a robot repeatedly works the motor harder. The per-cycle and daily limits are there for that. Repeated
  over-torque faults with the right amount of litter usually mean a dirty or worn gear track on the globe, a globe
  that isn't seated, or a tired motor.
- Whisker can change its cloud service without notice, which could stop LitterWatch working until pylitterbot
  catches up.

## Your data

Your Whisker password is stored in the macOS Keychain (through Apple's `security` tool, so updates don't trigger Keychain prompts) and sent only to Whisker. Settings are in
`~/Library/Application Support/LitterWatch/settings.json`; the log is `~/Library/Logs/LitterWatch.log`.

## Building

GitHub Actions builds the app on every push to `main` (`.github/workflows/build.yml`): tests, version
1.0.<build number>, PyInstaller build, self-tests of the packaged app (its window and Keychain, and the updater
downloading and checking the current release), then a release `v1.0.<n>` marked latest.

To run from source on a Mac (Python 3.11+):

    pip install -r requirements.txt
    python main.py

`python tests/test_core.py` runs the restart logic against a simulated robot; `python tests/test_report_updater.py`
checks bug report redaction and the updater's version and checksum logic. Open `litterwatch/ui/index.html` in a
browser to see the interface with sample data (`?phase=fixing`, `?phase=gaveup`, `?tab=settings` ...).
