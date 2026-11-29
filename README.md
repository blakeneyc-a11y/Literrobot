# Litter-Robot 3 watchdog

Runs on your Mac. Checks the robot every minute through Whisker's cloud. On an Over Torque Fault it turns
the robot off and on, waits for the clean cycle, and repeats: up to 8 times per stuck cycle and 20 a day.
It tells your phone if it gives up, and when a cycle completes after restarts.

The Mac must be awake. A Mac mini or iMac set never to sleep is fine; a MacBook that sleeps with the lid
shut is not.

## Setup (about 10 minutes)

1. Install uv (it handles Python and the library):

       curl -LsSf https://astral.sh/uv/install.sh | sh

2. Put `lr3_watchdog.py` and `local.lr3-watchdog.plist` in a folder called `lr3-watchdog` in your home folder.

3. Store your Whisker password in the Keychain (it prompts for the password):

       security add-generic-password -s litter-robot-watchdog -a you@example.com -w

4. Phone notifications: install the free **ntfy** app on your iPhone and subscribe to a topic with a long
   random name (e.g. `lr3-` followed by 20 random letters). Anyone who knows the name can read the messages, so
   don't make it guessable.

5. Try it by hand first in dry-run mode (logs what it would do, sends no commands):

       LR_EMAIL=you@example.com LR_DRY_RUN=1 ~/.local/bin/uv run ~/lr3-watchdog/lr3_watchdog.py

   It should print `Watching <robot name> (status RDY)`. Ctrl-C to stop.

6. Edit the plist: replace YOUR_MAC_USERNAME, YOUR_WHISKER_EMAIL and YOUR_NTFY_TOPIC. Then:

       cp ~/lr3-watchdog/local.lr3-watchdog.plist ~/Library/LaunchAgents/
       launchctl load ~/Library/LaunchAgents/local.lr3-watchdog.plist

   It now starts on login and restarts if it crashes. Log: `~/lr3-watchdog/watchdog.log`.
   To stop it: `launchctl unload ~/Library/LaunchAgents/local.lr3-watchdog.plist`.

## Settings (environment variables in the plist)

| Variable | Default | Meaning |
|---|---|---|
| LR_MAX_RESTARTS | 8 | Restarts per stuck cycle before giving up |
| LR_MAX_RESTARTS_PER_DAY | 20 | Hard daily cap |
| LR_POLL_SECONDS | 60 | How often it checks |
| LR_CYCLE_TIMEOUT | 600 | Seconds to wait for a cycle after a restart |
| LR_DRY_RUN | 0 | 1 = log only |
