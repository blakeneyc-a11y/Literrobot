"""The server's web layer against a simulated robot. Run: python tests/test_server.py"""
import asyncio
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litterwatch import server as srv  # noqa: E402
from litterwatch.core import Settings, Watchdog  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests_fake import FakeRobot, nosleep  # noqa: E402


async def main():
    data = Path(tempfile.mkdtemp())
    paths = srv.Paths(data)
    srv.write_private(paths.web_password, srv.hash_password("correct horse"))
    s = srv.Server(paths, version="test123",
                   watchdog=Watchdog(Settings(), lambda e: None, sleep=nosleep, state_path=paths.state))
    s.wd.settings = s.settings

    async def idle():
        await asyncio.sleep(3600)
    s.wd.run = idle                      # no real Whisker connection in tests
    s.check_updates_daily = idle
    client = TestClient(TestServer(s.make_app()))
    await client.start_server()
    try:
        # Everything except the login page needs the page password.
        r = await client.get("/", allow_redirects=False)
        assert r.status == 302 and r.headers["Location"] == "/login"
        r = await client.get("/api/state")
        assert r.status == 401
        r = await client.post("/api/cmd", json={"cmd": "action", "name": "clean"})
        assert r.status == 401
        r = await client.get("/api/health")
        assert r.status == 200

        # Wrong password, then right.
        r = await client.post("/login", data={"password": "nope"}, allow_redirects=False)
        assert r.status == 200 and "isn't right" in await r.text()
        r = await client.post("/login", data={"password": "correct horse"}, allow_redirects=False)
        assert r.status == 302 and srv.COOKIE in r.cookies
        assert r.headers.get("X-Frame-Options") == "DENY"

        # The page is the app's page, in web mode.
        r = await client.get("/")
        html = await r.text()
        assert "window.LW_WEB = true" in html and 'id="v-status"' in html

        # State.
        r = await client.get("/api/state")
        st = await r.json()
        assert st["phase"] in ("starting", "signin") and st["app"]["platform"] == "server"
        assert st["settings"]["mac_notifications"] is False

        # Signing in to Whisker stores the password privately and starts connecting.
        reconnects = []
        async def fake_reconnect():
            reconnects.append(1)
        s.wd.reconnect = fake_reconnect
        r = await client.post("/api/cmd", json={"cmd": "signIn", "email": "me@example.com", "password": "pw"})
        assert (await r.json())["ok"] and reconnects == [1]
        assert json.loads(paths.whisker.read_text()) == {"email": "me@example.com", "password": "pw"}
        assert stat.S_IMODE(os.stat(paths.whisker).st_mode) == 0o600
        assert s.get_password("me@example.com") == "pw" and s.get_password("other@example.com") is None

        # Robot actions go to the watchdog.
        s.wd.robot = FakeRobot(1)
        from pylitterbot.enums import LitterBoxStatus as S
        s.wd.robot.status = S.READY
        r = await client.post("/api/cmd", json={"cmd": "action", "name": "clean"})
        await asyncio.sleep(0.1)
        assert s.wd.robot.cleans == 1
        st = await (await client.get("/api/state")).json()
        assert st["robot"]["name"] == "Test robot"

        # Settings are saved; the Mac-only switch can't be turned on.
        await client.post("/api/cmd", json={"cmd": "settings", "data": {"max_restarts": 12, "mac_notifications": True}})
        saved = json.loads(paths.settings.read_text())
        assert saved["max_restarts"] == 12 and saved["mac_notifications"] is False

        # Bug report: no email, no password.
        r = await client.post("/api/cmd", json={"cmd": "bugReport"})
        rep = (await r.json())["report"]
        assert "LitterWatch bug report" in rep and "me@example.com" not in rep and '"pw"' not in rep

        # Signing out of the page ends the session.
        await client.post("/api/cmd", json={"cmd": "logout"})
        r = await client.get("/api/state")
        assert r.status == 401

        # Ten wrong passwords lock that address out, even with the right one.
        for _ in range(srv.MAX_FAILURES):
            await client.post("/login", data={"password": "wrong"}, allow_redirects=False)
        r = await client.post("/login", data={"password": "correct horse"}, allow_redirects=False)
        assert r.status == 200 and "Too many" in await r.text()
    finally:
        await client.close()

    # set-password command
    d2 = Path(tempfile.mkdtemp())
    sys.stdin = __import__("io").StringIO("a-long-password\n")
    srv.main(["--data", str(d2), "set-password", "--stdin"])
    assert srv.check_password("a-long-password", (d2 / "web-password").read_text())
    assert not srv.check_password("wrong", (d2 / "web-password").read_text())
    print("server tests passed")


asyncio.run(main())
