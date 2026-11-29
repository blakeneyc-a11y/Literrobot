# PyInstaller build for the Mac app: pyinstaller --noconfirm LitterWatch.spec
import sys

from PyInstaller.utils.hooks import collect_submodules

sys.path.insert(0, SPECPATH)  # noqa: F821 (set by PyInstaller)
from litterwatch import __version__  # noqa: E402

a = Analysis(
    ["main.py"],
    datas=[("litterwatch/ui", "ui")],
    hiddenimports=collect_submodules("keyring.backends") + collect_submodules("pylitterbot"),
    excludes=["tkinter", "pylitterbot.mcp", "aiortc", "aioice", "av"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="LitterWatch", console=False)
coll = COLLECT(exe, a.binaries, a.datas, name="LitterWatch")
app = BUNDLE(
    coll,
    name="LitterWatch.app",
    icon="assets/LitterWatch.icns",
    bundle_identifier="local.litterwatch",
    version=__version__,
    info_plist={
        "LSUIElement": True,               # menu bar only, no Dock icon
        "LSMinimumSystemVersion": "12.0",
        "NSHumanReadableCopyright": "Personal project. Not affiliated with Whisker.",
    },
)
