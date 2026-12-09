"""LitterWatch server: the watchdog without the Mac, with a web page for your phone.

Runs the same watchdog as the Mac app (litterwatch/core.py) and serves the same
interface (ui/index.html) over HTTP, behind a password. Meant to sit behind Caddy,
which adds HTTPS. See server/install.sh.

    python -m litterwatch.server serve [--host 127.0.0.1] [--port 8080]
    python -m litterwatch.server set-password          # prompts, or reads stdin with --stdin
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web

from litterwatch import __version__, report
from litterwatch.core import Settings, Watchdog

log = logging.getLogger("litterwatch")

HERE = Path(__file__).resolve().parent
UI_PAGE = HERE / "ui" / "index.html"
ICON = HERE.parent / "assets" / "icon-1024.png"
REPO_DIR = HERE.parent
COOKIE = "lw_session"
MAX_FAILURES = 10            # failed logins per address...
FAILURE_WINDOW = 15 * 60     # ...within this many seconds, then locked out until the window passes


class Paths:
    def __init__(self, data: Path) -> None:
        self.data = data
        self.settings = data / "settings.json"
        self.whisker = data / "whisker.json"
        self.web_password = data / "web-password"
        self.sessions = data / "sessions.json"
        self.state = data / "state.json"
        self.log = data / "litterwatch.log"
        self.reports = data / "reports"


# ---------- the page password ----------

def hash_password(password: str, salt: bytes | None = None, rounds: int = 300_000) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    return f"pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, rounds, salt, digest = stored.strip().split("$")
        test = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(test.hex(), digest)
    except (ValueError, TypeError):
        return False


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


# ---------- the server ----------

class Server:
    def __init__(self, paths: Paths, version: str | None = None, watchdog: Watchdog | None = None) -> None:
        self.paths = paths
        self.version = version or os.environ.get("LITTERWATCH_VERSION") or _git_version() or __version__
        self.settings = Settings.load(paths.settings)
        self.wd = watchdog or Watchdog(self.settings, self.get_password, mac_notify=None, state_path=paths.state)
        self.settings = self.wd.settings
        self.settings.mac_notifications = False   # no Mac here; phone notifications go through ntfy
        self.sessions: set[str] = self._load_sessions()
        self.failures: dict[str, list[float]] = {}
        self.update = {"state": "idle", "current": self.version, "latest": None, "notes": "", "message": "",
                       "progress": 0.0, "checkedAt": None}
        self.healthcheck_url = os.environ.get("HEALTHCHECK_URL", "").strip()
        self._tasks: list[asyncio.Task] = []

    # credentials

    def get_password(self, email: str) -> str | None:
        try:
            data = json.loads(self.paths.whisker.read_text())
        except (OSError, ValueError):
            return None
        return data.get("password") if data.get("email") == email else None

    # sessions

    def _load_sessions(self) -> set[str]:
        try:
            return set(json.loads(self.paths.sessions.read_text()))
        except (OSError, ValueError):
            return set()

    def _save_sessions(self) -> None:
        write_private(self.paths.sessions, json.dumps(sorted(self.sessions)))

    def signed_in(self, request: web.Request) -> bool:
        token = request.cookies.get(COOKIE, "")
        return bool(token) and any(hmac.compare_digest(token, t) for t in self.sessions)

    @staticmethod
    def client_ip(request: web.Request) -> str:
        peer = request.remote or ""
        forwarded = request.headers.get("X-Forwarded-For", "")
        if peer in ("127.0.0.1", "::1") and forwarded:
            return forwarded.split(",")[0].strip()   # Caddy on the same machine passes the real address
        return peer

    def locked_out(self, ip: str) -> bool:
        now = time.time()
        recent = [t for t in self.failures.get(ip, []) if now - t < FAILURE_WINDOW]
        self.failures[ip] = recent
        return len(recent) >= MAX_FAILURES

    # app

    def make_app(self) -> web.Application:
        app = web.Application(middlewares=[self.auth_middleware], client_max_size=64 * 1024)
        app.add_routes([
            web.get("/", self.page),
            web.get("/login", self.login_page),
            web.post("/login", self.login),
            web.post("/logout", self.logout),
            web.get("/icon.png", self.icon),
            web.get("/manifest.webmanifest", self.manifest),
            web.get("/api/health", self.health),
            web.get("/api/state", self.state),
            web.post("/api/cmd", self.command),
            web.get("/api/log", self.logfile),
        ])
        app.on_startup.append(self.start_background)
        app.on_cleanup.append(self.stop_background)
        return app

    PUBLIC = {"/login", "/icon.png", "/manifest.webmanifest", "/api/health"}

    @web.middleware
    async def auth_middleware(self, request: web.Request, handler):
        if request.path in self.PUBLIC or self.signed_in(request):
            resp = await handler(request)
        elif request.path.startswith("/api/"):
            resp = web.json_response({"error": "sign in"}, status=401)
        else:
            resp = web.HTTPFound("/login")
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        return resp

    async def start_background(self, app: web.Application) -> None:
        self._tasks.append(asyncio.create_task(self.wd.run()))
        if self.healthcheck_url:
            self._tasks.append(asyncio.create_task(self.ping_healthcheck()))
        self._tasks.append(asyncio.create_task(self.check_updates_daily()))

    async def stop_background(self, app: web.Application) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.wd.disconnect()

    # pages

    async def page(self, request: web.Request) -> web.Response:
        html = UI_PAGE.read_text()
        head = ('<script>window.LW_WEB = true;</script>\n'
                '<link rel="apple-touch-icon" href="/icon.png">\n<link rel="icon" href="/icon.png">\n'
                '<link rel="manifest" href="/manifest.webmanifest">\n'
                '<meta name="apple-mobile-web-app-capable" content="yes">\n'
                '<meta name="apple-mobile-web-app-title" content="LitterWatch">\n')
        html = html.replace("<head>", "<head>\n" + head, 1)
        return web.Response(text=html, content_type="text/html")

    async def login_page(self, request: web.Request, error: str = "") -> web.Response:
        if not self.paths.web_password.exists():
            error = "No page password is set. On the server, run: sudo litterwatch-password"
        return web.Response(text=LOGIN_HTML.replace("{{error}}", error), content_type="text/html")

    async def login(self, request: web.Request) -> web.StreamResponse:
        ip = self.client_ip(request)
        if self.locked_out(ip):
            return await self.login_page(request, "Too many wrong passwords. Try again in 15 minutes.")
        form = await request.post()
        password = str(form.get("password", ""))
        try:
            stored = self.paths.web_password.read_text()
        except OSError:
            stored = ""
        await asyncio.sleep(0.5)   # slows guessing
        if not stored or not check_password(password, stored):
            self.failures.setdefault(ip, []).append(time.time())
            log.warning("wrong page password from %s", ip)
            return await self.login_page(request, "That password isn't right.")
        token = secrets.token_urlsafe(32)
        self.sessions.add(token)
        self._save_sessions()
        log.info("signed in to the page from %s", ip)
        resp = web.HTTPFound("/")
        secure = request.secure or request.headers.get("X-Forwarded-Proto") == "https"
        resp.set_cookie(COOKIE, token, max_age=365 * 24 * 3600, httponly=True, secure=secure, samesite="Strict")
        return resp

    async def logout(self, request: web.Request) -> web.StreamResponse:
        self.sessions.discard(request.cookies.get(COOKIE, ""))
        self._save_sessions()
        resp = web.HTTPFound("/login")
        resp.del_cookie(COOKIE)
        return resp

    async def icon(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(ICON, headers={"Cache-Control": "max-age=86400"})

    async def manifest(self, request: web.Request) -> web.Response:
        return web.json_response({
            "name": "LitterWatch", "short_name": "LitterWatch", "start_url": "/", "display": "standalone",
            "background_color": "#f5f5f7", "theme_color": "#0a84ff",
            "icons": [{"src": "/icon.png", "sizes": "1024x1024", "type": "image/png"}],
        })

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "phase": self.wd.phase, "lastCheck": self.wd.last_check})

    # API

    def snapshot(self) -> dict:
        snap = self.wd.snapshot()
        snap["settings"]["mac_notifications"] = False
        snap["app"] = {"version": self.version, "platform": "server"}
        snap["update"] = dict(self.update)
        return snap

    async def state(self, request: web.Request) -> web.Response:
        return web.json_response(self.snapshot())

    async def command(self, request: web.Request) -> web.Response:
        try:
            msg = await request.json()
        except ValueError:
            return web.json_response({"error": "bad request"}, status=400)
        cmd = msg.get("cmd")
        if cmd == "signIn":
            email, password = str(msg.get("email", "")).strip(), str(msg.get("password", ""))
            if email and password:
                write_private(self.paths.whisker, json.dumps({"email": email, "password": password}))
                self.settings.email = email
                self.settings.save(self.paths.settings)
                await self.wd.reconnect()
        elif cmd == "signOut":
            self.paths.whisker.unlink(missing_ok=True)
            await self.wd.sign_out()
            self.settings.save(self.paths.settings)
        elif cmd == "settings":
            before = self.settings.poll_seconds
            data = {k: v for k, v in (msg.get("data") or {}).items() if k != "mac_notifications"}
            self.settings.update(data)
            self.settings.save(self.paths.settings)
            if self.settings.poll_seconds != before:
                self.wd.wake()
        elif cmd == "action":
            asyncio.create_task(self.wd.action(msg.get("name"), msg.get("value")))
            await asyncio.sleep(0.1)   # let it mark itself busy before the page asks again
        elif cmd == "refresh":
            self.wd.wake()
        elif cmd == "testNotify":
            if not self.settings.ntfy_topic:
                return web.json_response({"toast": "Set an ntfy topic first."})
            self.wd.notify("LitterWatch", "Test notification from your LitterWatch server.")
            return web.json_response({"toast": "Test sent"})
        elif cmd == "bugReport":
            return web.json_response({"report": self.bug_report()})
        elif cmd == "checkUpdate":
            asyncio.create_task(self.check_update())
        elif cmd == "installUpdate":
            asyncio.create_task(self.install_update())
        elif cmd == "logout":
            self.sessions.discard(request.cookies.get(COOKIE, ""))
            self._save_sessions()
        return web.json_response({"ok": True})

    async def logfile(self, request: web.Request) -> web.Response:
        return web.Response(text=self._log_tail(1000), content_type="text/plain")

    def _log_tail(self, n: int) -> str:
        lines: list[str] = []
        for f in (self.paths.log.with_name(self.paths.log.name + ".1"), self.paths.log):
            if f.exists():
                lines += f.read_text(errors="replace").splitlines()
        return "\n".join(lines[-n:])

    def bug_report(self) -> str:
        data, found = self.wd.diagnostics()
        text = report.build(
            version=self.version, mac=f"server, {os.uname().sysname} {os.uname().release} {os.uname().machine}",
            snapshot=self.snapshot(), robot_data=data, robots_found=found, log_text=self._log_tail(400),
            secrets=[self.settings.email, self.settings.ntfy_topic, self.healthcheck_url],
        )
        self.paths.reports.mkdir(parents=True, exist_ok=True)
        (self.paths.reports / f"report {time.strftime('%Y-%m-%d %H%M%S')}.txt").write_text(text)
        log.info("bug report made")
        return text

    # updates: the server runs from a git checkout; updating = pull main and restart

    async def _git(self, *args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", str(REPO_DIR), *args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(err.decode().strip() or f"git {args[0]} failed")
        return out.decode().strip()

    async def check_update(self) -> None:
        if self.update["state"] in ("checking", "installing"):
            return
        self.update.update(state="checking", message="")
        try:
            await self._git("fetch", "--quiet", "origin", "main")
            head, remote = await self._git("rev-parse", "--short", "HEAD"), await self._git("rev-parse", "--short", "FETCH_HEAD")
            self.update.update(current=head, latest=remote, checkedAt=time.time())
            if head == remote:
                self.update.update(state="uptodate", notes="")
            else:
                notes = await self._git("log", "-1", "--format=%s", "FETCH_HEAD")
                self.update.update(state="available", notes=notes)
        except Exception as e:
            log.warning("update check failed: %s", e)
            self.update.update(state="error", message="Couldn't check GitHub for updates.")

    async def install_update(self) -> None:
        if self.update["state"] == "installing":
            return
        self.update.update(state="installing", message="LitterWatch will restart in a moment.")
        try:
            await self._git("pull", "--ff-only", "--quiet", "origin", "main")
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "pip", "install", "--quiet", "-r", str(REPO_DIR / "requirements-server.txt"))
            if await proc.wait() != 0:
                raise RuntimeError("installing the new requirements failed")
            log.info("updated to %s; restarting", await self._git("rev-parse", "--short", "HEAD"))
            await asyncio.sleep(1)
            os._exit(0)   # systemd starts the new version
        except Exception as e:
            log.exception("update failed")
            self.update.update(state="error", message=f"Update failed: {e}")

    async def check_updates_daily(self) -> None:
        await asyncio.sleep(60)
        while True:
            if self.settings.auto_update_check:
                await self.check_update()
            await asyncio.sleep(24 * 3600)

    async def ping_healthcheck(self) -> None:
        """Tells a dead man's switch (e.g. healthchecks.io) that the server is alive, every 5 minutes."""
        async with ClientSession(timeout=ClientTimeout(total=20)) as session:
            while True:
                try:
                    async with session.get(self.healthcheck_url) as resp:
                        await resp.read()
                except Exception as e:
                    log.warning("healthcheck ping failed: %s", e)
                await asyncio.sleep(300)


def _git_version() -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(REPO_DIR), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes">
<link rel="apple-touch-icon" href="/icon.png"><link rel="icon" href="/icon.png">
<title>LitterWatch</title>
<style>
:root { --bg:#f5f5f7; --card:#fff; --text:#1d1d1f; --sub:#6e6e73; --line:rgba(0,0,0,.14); --accent:#0a84ff; --bad:#d93f3f; }
@media (prefers-color-scheme: dark) { :root { --bg:#1c1c1e; --card:#2c2c2e; --text:#f5f5f7; --sub:#98989d; --line:rgba(255,255,255,.16); --bad:#ff6b6b; } }
* { box-sizing: border-box; }
body { margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg); color:var(--text);
  font:15px/1.4 -apple-system, BlinkMacSystemFont, "Helvetica Neue", sans-serif; padding:16px; }
form { width:100%; max-width:340px; text-align:center; }
img { width:64px; height:64px; border-radius:15px; }
h1 { font-size:20px; margin:14px 0 4px; } p { color:var(--sub); margin:0 0 20px; }
input { width:100%; font:inherit; color:inherit; background:var(--card); border:1px solid var(--line); border-radius:10px; padding:11px 12px; }
input:focus { outline:none; border-color:var(--accent); }
button { width:100%; margin-top:12px; font:inherit; font-weight:600; color:#fff; background:var(--accent); border:0; border-radius:10px; padding:11px; }
.error { color:var(--bad); font-size:13px; min-height:18px; margin-top:10px; }
</style></head>
<body><form method="post" action="/login">
<img src="/icon.png" alt="">
<h1>LitterWatch</h1><p>Enter your LitterWatch page password.</p>
<input type="password" name="password" autocomplete="current-password" placeholder="Page password" required autofocus>
<button type="submit">Open</button>
<div class="error">{{error}}</div>
</form></body></html>
"""


def setup_logging(paths: Paths) -> None:
    paths.data.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(paths.log, maxBytes=1_000_000, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler()])
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="litterwatch-server")
    parser.add_argument("--data", default=os.environ.get("LITTERWATCH_DATA", "/var/lib/litterwatch"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    setpw = sub.add_parser("set-password")
    setpw.add_argument("--stdin", action="store_true", help="read the password from standard input")
    args = parser.parse_args(argv)
    paths = Paths(Path(args.data))

    if args.cmd == "set-password":
        if args.stdin:
            password = sys.stdin.readline().rstrip("\n")
        else:
            password = getpass.getpass("New page password: ")
            if password != getpass.getpass("Again: "):
                sys.exit("The two didn't match.")
        if len(password) < 8:
            sys.exit("Use at least 8 characters.")
        write_private(paths.web_password, hash_password(password))
        # Changing the password signs out every phone and browser.
        write_private(paths.sessions, "[]")
        print("Page password set. Everyone signed in before has to sign in again.")
        return

    setup_logging(paths)
    server = Server(paths)
    log.info("LitterWatch server (version %s) starting", server.version)
    web.run_app(server.make_app(), host=args.host, port=args.port, print=None, access_log=None)


if __name__ == "__main__":
    main()
