"""LitterWatch: the menu bar app.

A paw in the menu bar. Click it for a popover (a web view showing ui/index.html);
right-click for Quit. The watchdog runs on an asyncio loop in a background thread;
the popover talks to it through a WKScriptMessageHandler.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import plistlib
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import objc
from AppKit import (
    NSApp,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSEventMaskLeftMouseUp,
    NSEventMaskRightMouseUp,
    NSEventTypeRightMouseUp,
    NSImage,
    NSMenu,
    NSMenuItem,
    NSMinYEdge,
    NSPopover,
    NSPasteboard,
    NSPasteboardTypeString,
    NSPopoverBehaviorTransient,
    NSStatusBar,
    NSVariableStatusItemLength,
    NSViewController,
)
from Foundation import NSURL, NSMakeRect, NSObject, NSTimer
from PyObjCTools import AppHelper
from WebKit import WKUserContentController, WKWebView, WKWebViewConfiguration

from litterwatch import __version__, report
from litterwatch.core import Settings, Watchdog
from litterwatch.updater import Updater

APP = "LitterWatch"
KEYCHAIN_SERVICE = "LitterWatch"
SECURITY = "/usr/bin/security"
SELFTEST = "--selftest" in sys.argv
HOME = Path(os.environ.get("LITTERWATCH_HOME") or ("/tmp/litterwatch-selftest" if SELFTEST else Path.home()))
SUPPORT = HOME / "Library/Application Support/LitterWatch"
SETTINGS = SUPPORT / "settings.json"
LOGFILE = HOME / "Library/Logs/LitterWatch.log"
AGENT = HOME / "Library/LaunchAgents/local.litterwatch.plist"
UPDATE_DIR = HOME / "Library/Caches/LitterWatch/update"
UPDATE_EVERY = 6 * 3600
REPORTS = HOME / "Library/Logs/LitterWatch reports"
RESOURCES = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
POPOVER_SIZE = (360, 600)

ICONS = {  # SF Symbols, drawn as template images so they follow the menu bar's colour
    "fixing": "arrow.triangle.2.circlepath",
    "stuck": "exclamationmark.triangle.fill",
    "gaveup": "exclamationmark.triangle.fill",
    "error": "exclamationmark.triangle",
    "offline": "wifi.slash",
    "off": "pawprint",
    "signin": "pawprint",
}

log = logging.getLogger("litterwatch")


# The password is kept in the login Keychain through Apple's `security` tool rather than
# by the app itself. Keychain items remember which program created them; LitterWatch's
# signature changes with every build, so items it created would make macOS ask for
# permission again after each update. Items created by `security` don't.

def get_password(email: str) -> str | None:
    r = subprocess.run([SECURITY, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", email, "-w"],
                       capture_output=True, text=True)
    return r.stdout.rstrip("\n") if r.returncode == 0 else None


def set_password(email: str, password: str) -> None:
    subprocess.run([SECURITY, "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", email, "-w", password],
                   capture_output=True, check=True)


def delete_password(email: str) -> None:
    subprocess.run([SECURITY, "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", email], capture_output=True)


def mac_notify(title: str, text: str) -> None:
    subprocess.Popen(
        ["osascript", "-e", "on run argv", "-e",
         "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run", title, text],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def app_bundle() -> Path | None:
    exe = Path(sys.executable).resolve()
    for p in exe.parents:
        if p.suffix == ".app":
            return p
    return None


class Controller(NSObject, protocols=[objc.protocolNamed("WKScriptMessageHandler")]):
    # ---------- setup ----------

    def setUp(self):
        self.settings = Settings.load(SETTINGS)
        self.wd = Watchdog(self.settings, get_password, mac_notify=mac_notify)
        self.loop = asyncio.new_event_loop()
        self.caffeinate = None
        self.last_json = None
        self.ui_ready = False
        self.selftest_started = time.time()
        threading.Thread(target=self.runLoop, daemon=True).start()
        self.updater = Updater(__version__, app_bundle(), UPDATE_DIR, on_available=self.announceUpdate)
        self.next_update_check = time.time() + 30

        self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        button = self.item.button()
        button.setTarget_(self)
        button.setAction_("clicked:")
        button.sendActionOn_(NSEventMaskLeftMouseUp | NSEventMaskRightMouseUp)
        self.icon_name = None
        self.setIcon_("pawprint.fill")

        self.menu = NSMenu.alloc().init()
        self.menu.addItemWithTitle_action_keyEquivalent_("Open LitterWatch", "openPopover:", "").setTarget_(self)
        self.menu.addItem_(NSMenuItem.separatorItem())
        self.menu.addItemWithTitle_action_keyEquivalent_("Quit LitterWatch", "terminate:", "q")

        config = WKWebViewConfiguration.alloc().init()
        ucc = WKUserContentController.alloc().init()
        ucc.addScriptMessageHandler_name_(self, "lw")
        config.setUserContentController_(ucc)
        self.web = WKWebView.alloc().initWithFrame_configuration_(NSMakeRect(0, 0, *POPOVER_SIZE), config)
        try:
            self.web.setValue_forKey_(False, "drawsBackground")  # no white flash in dark mode
        except Exception:
            pass
        page = RESOURCES / "ui" / "index.html"
        self.web.loadFileURL_allowingReadAccessToURL_(
            NSURL.fileURLWithPath_(str(page)), NSURL.fileURLWithPath_(str(page.parent)))

        vc = NSViewController.alloc().init()
        vc.setView_(self.web)
        self.popover = NSPopover.alloc().init()
        self.popover.setContentSize_(POPOVER_SIZE)
        self.popover.setBehavior_(NSPopoverBehaviorTransient)
        self.popover.setAnimates_(True)
        self.popover.setContentViewController_(vc)

        self.applyKeepAwake()
        self.timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            1.0, self, "tick:", None, True)
        if not self.settings.email or SELFTEST:
            # First run: show the sign-in straight away.
            NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                0.8, self, "openPopover:", None, False)
        return self

    def runLoop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.wd.run())

    @objc.python_method
    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    @objc.python_method
    def later(self, fn, *args):
        self.loop.call_soon_threadsafe(fn, *args)

    # ---------- status item & popover ----------

    def setIcon_(self, name):
        if name == self.icon_name:
            return
        img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, APP)
        if img is None:
            return
        img.setTemplate_(True)
        self.item.button().setImage_(img)
        self.icon_name = name

    def clicked_(self, sender):
        event = NSApp.currentEvent()
        if event is not None and event.type() == NSEventTypeRightMouseUp:
            self.popover.performClose_(None)
            self.item.popUpStatusItemMenu_(self.menu)
        elif self.popover.isShown():
            self.popover.performClose_(None)
        else:
            self.openPopover_(None)

    def openPopover_(self, sender):
        button = self.item.button()
        self.popover.showRelativeToRect_ofView_preferredEdge_(button.bounds(), button, NSMinYEdge)
        NSApp.activateIgnoringOtherApps_(True)
        self.last_json = None
        self.push()

    # ---------- state to the page ----------

    @objc.python_method
    async def _snapshot(self):
        return json.dumps(self.wd.snapshot())

    def state_json(self):
        try:
            snap = json.loads(self.submit(self._snapshot()).result(timeout=0.5))
        except Exception:
            return None
        snap["app"] = {"version": __version__, "openAtLogin": AGENT.exists(), "canOpenAtLogin": app_bundle() is not None}
        snap["update"] = self.updater.snapshot()
        return json.dumps(snap)

    def push(self):
        if not self.ui_ready:
            return
        js = self.state_json()
        if js is None or js == self.last_json:
            return
        self.last_json = js
        self.web.evaluateJavaScript_completionHandler_(f"window.lwUpdate({js})", None)

    def tick_(self, timer):
        phase = self.wd.phase
        self.setIcon_(ICONS.get(phase, "pawprint.fill"))
        if (self.settings.auto_update_check and not SELFTEST and time.time() >= self.next_update_check
                and self.updater.state not in ("available", "downloading", "installing")):
            self.next_update_check = time.time() + UPDATE_EVERY
            self.inBackground(self.updater.check, True)
        if self.popover.isShown():
            self.push()
        if SELFTEST:
            self.selftestTick()

    # ---------- messages from the page ----------

    def userContentController_didReceiveScriptMessage_(self, controller, message):
        try:
            msg = json.loads(str(message.body()))
            self.handle(msg)
        except Exception:
            log.exception("bad message from page")

    @objc.python_method
    def handle(self, msg):
        cmd = msg.get("cmd")
        if cmd == "ready":
            self.ui_ready = True
            self.last_json = None
            self.push()
        elif cmd == "signIn":
            email, password = msg.get("email", "").strip(), msg.get("password", "")
            if email and password:
                set_password(email, password)
                self.settings.email = email
                self.settings.save(SETTINGS)
                self.submit(self.wd.reconnect())
        elif cmd == "signOut":
            email = self.settings.email
            delete_password(email)
            self.submit(self.wd.sign_out()).add_done_callback(lambda _: self.settings.save(SETTINGS))
        elif cmd == "settings":
            before = self.settings.poll_seconds
            self.settings.update(msg.get("data", {}))
            self.settings.save(SETTINGS)
            self.applyKeepAwake()
            if self.settings.poll_seconds != before:
                self.later(self.wd.wake)
        elif cmd == "action":
            self.submit(self.wd.action(msg.get("name"), msg.get("value")))
        elif cmd == "refresh":
            self.later(self.wd.wake)
        elif cmd == "testNotify":
            self.later(self.wd.notify, "LitterWatch", "Test notification. Notifications are working.")
        elif cmd == "app" and msg.get("key") == "openAtLogin":
            self.setOpenAtLogin(bool(msg.get("value")))
        elif cmd == "checkUpdate":
            self.next_update_check = time.time() + UPDATE_EVERY
            self.inBackground(self.updater.check, False)
        elif cmd == "installUpdate":
            self.inBackground(self.updater.install, lambda: AppHelper.callAfter(NSApp.terminate_, None))
        elif cmd == "bugReport":
            self.makeReport()
        elif cmd == "showReport" and getattr(self, "last_report", None):
            subprocess.Popen(["open", "-R", str(self.last_report)])
        elif cmd == "openLog":
            subprocess.Popen(["open", "-a", "Console", str(LOGFILE)])
        elif cmd == "close":
            self.popover.performClose_(None)
        elif cmd == "quit":
            NSApp.terminate_(None)
        self.last_json = None
        self.push()

    # ---------- bug reports ----------

    @objc.python_method
    async def _diagnostics(self):
        data, found = self.wd.diagnostics()
        return self.wd.snapshot(), data, found

    @objc.python_method
    def makeReport(self):
        try:
            snap, data, found = self.submit(self._diagnostics()).result(timeout=3)
            snap["update"] = self.updater.snapshot()
            lines = []
            for f in (LOGFILE.with_name(LOGFILE.name + ".1"), LOGFILE):
                if f.exists():
                    lines += f.read_text(errors="replace").splitlines()
            model = subprocess.run(["sysctl", "-n", "hw.model"], capture_output=True, text=True).stdout.strip()
            text = report.build(
                version=__version__,
                mac=f"macOS {platform.mac_ver()[0]}, {model or platform.machine()}",
                snapshot=snap, robot_data=data, robots_found=found,
                log_text="\n".join(lines[-400:]),
                secrets=[self.settings.email, self.settings.ntfy_topic, os.environ.get("USER", "")],
            )
            REPORTS.mkdir(parents=True, exist_ok=True)
            self.last_report = REPORTS / f"LitterWatch report {time.strftime('%Y-%m-%d %H%M%S')}.txt"
            self.last_report.write_text(text)
            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(text, NSPasteboardTypeString)
            log.info("bug report saved to %s", self.last_report)
            self.toast("Bug report copied. Paste it into your message.")
        except Exception as e:
            log.exception("bug report failed")
            self.toast(f"Couldn't make the report: {e}")

    @objc.python_method
    def toast(self, text):
        self.web.evaluateJavaScript_completionHandler_(f"window.lwToast({json.dumps(text)})", None)

    # ---------- updates ----------

    @objc.python_method
    def inBackground(self, fn, *args):
        threading.Thread(target=fn, args=args, daemon=True).start()

    @objc.python_method
    def announceUpdate(self, version):
        if self.settings.mac_notifications:
            mac_notify("LitterWatch", f"Version {version} is available. Click the paw, then Update.")

    # ---------- Mac integration ----------

    def applyKeepAwake(self):
        want = self.settings.keep_awake
        running = self.caffeinate is not None and self.caffeinate.poll() is None
        if want and not running:
            # -i: no idle sleep while LitterWatch runs. The display can still sleep.
            self.caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        elif not want and running:
            self.caffeinate.terminate()
            self.caffeinate = None

    @objc.python_method
    def setOpenAtLogin(self, on):
        bundle = app_bundle()
        if on and bundle:
            AGENT.parent.mkdir(parents=True, exist_ok=True)
            AGENT.write_bytes(plistlib.dumps({
                "Label": "local.litterwatch",
                "ProgramArguments": ["/usr/bin/open", "-a", str(bundle)],
                "RunAtLoad": True,
            }))
        elif not on and AGENT.exists():
            AGENT.unlink()

    # ---------- self-test (used by the build to check the packaged app) ----------

    def selftestTick(self):
        elapsed = time.time() - self.selftest_started
        if self.ui_ready and elapsed > 3 and not getattr(self, "selftest_asked", False):
            self.selftest_asked = True
            js = ("JSON.stringify({signin: !!document.querySelector('#signinForm'), "
                  "visible: document.querySelector('#v-signin').classList.contains('on'), "
                  "title: document.querySelector('.signin h1') && document.querySelector('.signin h1').textContent})")
            self.web.evaluateJavaScript_completionHandler_(js, self.selftestResult)
        elif elapsed > 40:
            print("SELFTEST FAIL: page never reported ready" if not self.ui_ready else "SELFTEST FAIL: no answer", flush=True)
            os._exit(1)

    @objc.python_method
    def selftestResult(self, result, error):
        ok = error is None and result and json.loads(str(result)).get("signin")
        # Keychain round trip through `security`, with a throwaway entry.
        probe = f"selftest-{os.getpid()}@example.com"
        try:
            set_password(probe, "secret")
            kc = get_password(probe) == "secret"
        finally:
            delete_password(probe)
        tls = self.selftestTLS()
        print(f"SELFTEST page={result} error={error} phase={self.wd.phase} keychain={kc} tls={tls}", flush=True)
        os._exit(0 if ok and self.wd.phase == "signin" and kc and tls else 1)

    @objc.python_method
    def selftestTLS(self):
        """HTTPS to Whisker and GitHub with the app's own certificates, through urllib and aiohttp."""
        import urllib.error
        import urllib.request

        import aiohttp

        cafile = os.environ.get("SSL_CERT_FILE", "")
        inside = cafile.startswith(str(RESOURCES)) and os.path.exists(cafile)
        print(f"SELFTEST certificates: {cafile} (inside the app: {inside})", flush=True)
        ok = inside
        for url in ("https://v2.api.whisker.iothings.site/", "https://api.github.com/"):
            try:
                urllib.request.urlopen(url, timeout=20)
            except urllib.error.HTTPError:
                pass  # any HTTP answer means the secure connection worked
            except Exception as e:
                print(f"SELFTEST urllib {url}: {e}", flush=True)
                ok = False

        async def aio(url):
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    return resp.status

        try:
            status = self.submit(aio("https://v2.api.whisker.iothings.site/")).result(timeout=25)
            print(f"SELFTEST aiohttp Whisker: HTTP {status}", flush=True)
        except Exception as e:
            print(f"SELFTEST aiohttp Whisker: {e}", flush=True)
            ok = False
        return ok


def edit_menu():
    """Accessory apps have no menu bar, but Cmd-C/V/X/A/Z in the sign-in fields need these items."""
    main = NSMenu.alloc().init()
    top = NSMenuItem.alloc().init()
    main.addItem_(top)
    edit = NSMenu.alloc().initWithTitle_("Edit")
    for title, action, key in [("Undo", "undo:", "z"), ("Redo", "redo:", "Z"), ("Cut", "cut:", "x"),
                               ("Copy", "copy:", "c"), ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a")]:
        edit.addItemWithTitle_action_keyEquivalent_(title, action, key)
    top.setSubmenu_(edit)
    return main


def selftest_update():
    """Used by the build: download and check the current latest release, without installing it."""
    u = Updater(__version__, None, Path("/tmp/litterwatch-selftest/update"))
    u.check()
    print(f"UPDATE-SELFTEST check: state={u.state} latest={u.latest} message={u.message!r}", flush=True)
    if u.state not in ("available", "uptodate"):
        return 1
    staged = u.install(lambda: None, require_newer=False, swap=False)
    print(f"UPDATE-SELFTEST install: state={u.state} staged={staged} message={u.message!r}", flush=True)
    return 0 if staged and staged.exists() else 1


def log_crashes():
    def hook(kind, value, tb):
        log.critical("unhandled error", exc_info=(kind, value, tb))
    sys.excepthook = hook
    threading.excepthook = lambda a: log.critical("unhandled error in %s", a.thread, exc_info=(a.exc_type, a.exc_value, a.exc_traceback))


def main():
    if "--selftest-update" in sys.argv:
        logging.basicConfig(level=logging.INFO)
        sys.exit(selftest_update())
    LOGFILE.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOGFILE, maxBytes=1_000_000, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler()])
    log_crashes()
    log.info("LitterWatch %s starting on macOS %s (%s)", __version__, platform.mac_ver()[0], platform.machine())

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    app.setMainMenu_(edit_menu())
    global CONTROLLER
    CONTROLLER = Controller.alloc().init().setUp()  # module global keeps it alive
    AppHelper.runEventLoop()


if __name__ == "__main__":
    main()
