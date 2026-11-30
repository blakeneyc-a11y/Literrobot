"""Bug report redaction and updater logic. Run: python tests/test_report_updater.py"""
import hashlib
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from litterwatch import report, updater  # noqa: E402

# --- report: personal details never survive ---
snap = {
    "phase": "error", "message": "Sign-in failed for me@mail.com", "lastCheck": None,
    "settings": {"email": "me@mail.com", "ntfy_topic": "litterwatch-secret123", "max_restarts": 8},
    "history": [{"t": 1700000000, "kind": "error", "text": "token eyJabcdefghij.klmnopqrstuv.wxyz0123456789 rejected"}],
}
robot = {"unitStatus": "OTF", "litterRobotSerial": "LR3C123456", "litterRobotId": "a1b2c3", "userId": "u-77",
         "nested": {"wifiSsid": "HomeNet", "cycleCount": 12}}
text = report.build(version="1.0.9", mac="macOS 15.1, Mac14,2", snapshot=snap, robot_data=robot,
                    robots_found=["LitterRobot3 (Litter-Robot)"],
                    log_text="2026 INFO user me@mail.com topic litterwatch-secret123 id 0123456789abcdef0123456789abcdef",
                    secrets=["me@mail.com", "litterwatch-secret123"])
for secret in ["me@mail.com", "litterwatch-secret123", "LR3C123456", "a1b2c3", "u-77", "HomeNet", "eyJabcdefghij",
               "0123456789abcdef0123456789abcdef"]:
    assert secret not in text, f"{secret} leaked"
for kept in ['"unitStatus": "OTF"', '"cycleCount": 12', "1.0.9", "macOS 15.1", '"max_restarts": 8', "What's happening"]:
    assert kept in text, f"{kept} missing"

# --- updater: versions ---
assert updater.parse_version("v1.0.12") == (1, 0, 12)
assert updater.parse_version("latest") is None
assert updater.is_newer("1.0.10", "1.0.9") and not updater.is_newer("1.0.9", "1.0.9")
assert not updater.is_newer("1.0.10", "1.0.dev")  # a build from source never updates itself


def fake(release):
    u = updater.Updater("1.0.5", Path("/Applications/LitterWatch.app"), Path(tempfile.mkdtemp()))
    u._get_json = lambda url: release
    return u


asset = {"name": "LitterWatch.zip", "browser_download_url": "https://example/zip", "size": 10}
u = fake({"tag_name": "v1.0.7", "body": "Fixes\nmore", "assets": [asset]})
seen = []
u.on_available = seen.append
u.check()
assert u.state == "available" and u.latest == "1.0.7" and seen == ["1.0.7"]
u.check()
assert seen == ["1.0.7"], "announced the same version twice"

u = fake({"tag_name": "v1.0.5", "assets": [asset]})
u.check()
assert u.state == "uptodate"
u = fake({"tag_name": "v1.0.9", "assets": []})  # release without the zip
u.check()
assert u.state == "uptodate"


def boom(url):
    raise OSError("offline")


u = fake({})
u._get_json = boom
u.check(quiet=True)
assert u.state == "idle" and not u.message
u.check()
assert u.state == "error" and "GitHub" in u.message

# --- updater: checksum ---
f = Path(tempfile.mkdtemp()) / "x.zip"
f.write_bytes(b"hello")
updater.Updater._verify_checksum(f, "sha256:" + hashlib.sha256(b"hello").hexdigest())
updater.Updater._verify_checksum(f, None)
try:
    updater.Updater._verify_checksum(f, "sha256:" + "0" * 64)
    raise AssertionError("bad checksum accepted")
except updater.UpdateError:
    pass

# --- updater: refuses to run from a translocated or unwritable location ---
u = updater.Updater("1.0.5", Path("/private/var/folders/x/AppTranslocation/ABC/d/LitterWatch.app"), Path(tempfile.mkdtemp()))
assert "Applications" in u.problem_with_location()
u = updater.Updater("1.0.5", None, Path(tempfile.mkdtemp()))
assert u.problem_with_location()
print("report and updater tests passed")
