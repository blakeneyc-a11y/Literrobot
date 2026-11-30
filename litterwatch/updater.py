"""Self-update from the GitHub releases of this repository.

check() asks GitHub for the latest release. install() downloads LitterWatch.zip,
checks it (checksum, bundle id, newer version, code signature), and hands over to
a small shell script that waits for the app to quit, swaps the new app into
place and opens it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import plistlib
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Callable

log = logging.getLogger("litterwatch")

REPO = "blakeneyc-a11y/Literrobot"
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET = "LitterWatch.zip"
BUNDLE_ID = "local.litterwatch"

SWAP_SCRIPT = r"""#!/bin/sh
# Wait for LitterWatch to quit, put the new copy in place, open it.
PID="$1"; OLD="$2"; NEW="$3"
i=0
while kill -0 "$PID" 2>/dev/null && [ $i -lt 120 ]; do sleep 0.5; i=$((i+1)); done
echo "$(date) updater: replacing $OLD"
if mv "$OLD" "$OLD.old-version"; then
  if mv "$NEW" "$OLD"; then
    rm -rf "$OLD.old-version"
  else
    echo "updater: couldn't move the new version in; putting the old one back"
    mv "$OLD.old-version" "$OLD"
  fi
fi
xattr -dr com.apple.quarantine "$OLD" 2>/dev/null
open "$OLD"
"""


def parse_version(text: str | None) -> tuple[int, ...] | None:
    try:
        return tuple(int(p) for p in str(text).strip().lstrip("v").split("."))
    except (ValueError, AttributeError):
        return None


def is_newer(candidate: str | None, current: str) -> bool:
    c, cur = parse_version(candidate), parse_version(current)
    return c is not None and cur is not None and c > cur


class Updater:
    def __init__(self, current: str, bundle: Path | None, work_dir: Path,
                 on_available: Callable[[str], None] | None = None) -> None:
        self.current = current
        self.bundle = bundle
        self.work_dir = work_dir
        self.on_available = on_available
        self.state = "idle"        # idle|checking|uptodate|available|downloading|installing|error
        self.latest: str | None = None
        self.notes = ""
        self.message = ""
        self.progress = 0.0
        self.checked_at: float | None = None
        self._asset: dict | None = None
        self._announced: str | None = None

    def snapshot(self) -> dict:
        return {
            "state": self.state, "current": self.current, "latest": self.latest, "notes": self.notes,
            "message": self.message, "progress": round(self.progress, 3), "checkedAt": self.checked_at,
        }

    @property
    def busy(self) -> bool:
        return self.state in ("checking", "downloading", "installing")

    # ---------- checking ----------

    def _get_json(self, url: str) -> dict:
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": "LitterWatch-updater"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.load(resp)

    def check(self, quiet: bool = False) -> None:
        """Ask GitHub for the latest release. `quiet`: a background check, so failures only go to the log."""
        if self.busy:
            return
        previous = self.state
        self.state, self.message = "checking", ""
        try:
            rel = self._get_json(LATEST_API)
            asset = next((a for a in rel.get("assets", []) if a.get("name") == ASSET), None)
            self.latest = str(rel.get("tag_name", "")).lstrip("v") or None
            self.notes = (rel.get("body") or "").strip()
            self._asset = asset
            self.checked_at = time.time()
            if asset and is_newer(self.latest, self.current):
                self.state = "available"
                if self.on_available and self._announced != self.latest:
                    self._announced = self.latest
                    self.on_available(self.latest)
            else:
                self.state = "uptodate"
            log.info("update check: current %s, latest %s -> %s", self.current, self.latest, self.state)
        except Exception as e:
            log.warning("update check failed: %s", e)
            if quiet:
                self.state = previous if previous not in ("checking",) else "idle"
            else:
                self.state, self.message = "error", "Couldn't reach GitHub to check for updates."

    # ---------- installing ----------

    def problem_with_location(self) -> str | None:
        if self.bundle is None:
            return "Updates only work in the packaged app."
        if "/AppTranslocation/" in str(self.bundle):
            return "Move LitterWatch into your Applications folder, open it from there, then update."
        if not os.access(self.bundle.parent, os.W_OK) or not os.access(self.bundle, os.W_OK):
            return f"LitterWatch can't replace itself in {self.bundle.parent}. Move it to Applications."
        return None

    def install(self, quit_app: Callable[[], None], require_newer: bool = True,
                swap: bool = True) -> Path | None:
        """Download, check, stage, then (if `swap`) start the swap script and quit. Returns the staged app."""
        if self.busy:
            return None
        try:
            if swap and (problem := self.problem_with_location()):
                raise UpdateError(problem)
            if not self._asset:
                raise UpdateError("No update to install. Check again first.")
            self.state, self.message, self.progress = "downloading", "", 0.0

            if self.work_dir.exists():
                shutil.rmtree(self.work_dir)
            self.work_dir.mkdir(parents=True)
            zip_path = self.work_dir / ASSET
            self._download(self._asset["browser_download_url"], zip_path, self._asset.get("size") or 0)
            self._verify_checksum(zip_path, self._asset.get("digest"))

            self.state = "installing"
            staged = self.work_dir / "new"
            _run(["ditto", "-x", "-k", str(zip_path), str(staged)], "Couldn't unzip the update.")
            new_app = staged / "LitterWatch.app"
            info = plistlib.loads((new_app / "Contents/Info.plist").read_bytes())
            if info.get("CFBundleIdentifier") != BUNDLE_ID:
                raise UpdateError("The download isn't LitterWatch.")
            new_version = info.get("CFBundleShortVersionString")
            if require_newer and not is_newer(new_version, self.current):
                raise UpdateError(f"The download is version {new_version}, not newer than {self.current}.")
            _run(["codesign", "--verify", "--deep", "--strict", str(new_app)], "The download failed its signature check.")
            log.info("update %s staged at %s", new_version, new_app)

            if swap:
                assert self.bundle
                script = self.work_dir / "swap.sh"
                script.write_text(SWAP_SCRIPT)
                logfile = open(self.work_dir / "swap.log", "a")
                subprocess.Popen(["/bin/sh", str(script), str(os.getpid()), str(self.bundle), str(new_app)],
                                 stdout=logfile, stderr=logfile, start_new_session=True)
                self.message = "LitterWatch will reopen in a moment."
                quit_app()
            return new_app
        except UpdateError as e:
            self.state, self.message = "error", str(e)
        except Exception as e:
            log.exception("update failed")
            self.state, self.message = "error", f"Update failed: {e}"
        return None

    def _download(self, url: str, dest: Path, size: int) -> None:
        req = urllib.request.Request(url, headers={"User-Agent": "LitterWatch-updater"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
            total = int(resp.headers.get("Content-Length") or size or 0)
            done = 0
            while chunk := resp.read(256 * 1024):
                out.write(chunk)
                done += len(chunk)
                if total:
                    self.progress = min(1.0, done / total)

    @staticmethod
    def _verify_checksum(path: Path, digest: str | None) -> None:
        if not digest or not digest.startswith("sha256:"):
            return  # older releases have no digest; the signature check still runs
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        if h.hexdigest() != digest.split(":", 1)[1]:
            raise UpdateError("The download was damaged (checksum mismatch). Try again.")


class UpdateError(Exception):
    pass


def _run(cmd: list[str], failure: str) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        log.warning("%s: %s", " ".join(cmd), r.stderr.strip())
        raise UpdateError(failure)
