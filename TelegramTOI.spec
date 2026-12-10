# PyInstaller build spec for the TelegramTOI desktop app.
#   uv run pyinstaller TelegramTOI.spec
# Produces dist/TelegramTOI/ (a folder app; TelegramTOI.app on macOS).
# PyInstaller does not cross-compile — build on each target OS (or in CI).

import sys
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

FAST_BUILD = os.getenv("TELEGRAMTOI_FAST_BUILD", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
# TELEGRAMTOI_NO_UPX=1 skips UPX compression without renaming the output,
# so local rebuilds stay in dist/TelegramTOI/ (desktop shortcut unaffected).
NO_UPX = os.getenv("TELEGRAMTOI_NO_UPX", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
USE_UPX = not FAST_BUILD and not NO_UPX
APP_BUILD_NAME = "TelegramTOI-fast" if FAST_BUILD else "TelegramTOI"

datas = [(".env.sample", ".")]
if Path(".env").exists():
    datas.append((".env", "."))
datas += collect_data_files("customtkinter")
datas += collect_data_files("langdetect")

# No hidden imports for telethon: static analysis already pulls in all of
# its submodules except telethon.sync, which this app never imports (it uses
# the async TelegramClient API only). collect_submodules("telethon") added
# nothing but ~10s of Analysis time. Verified by PYZ module diff + smoke
# tests (worker --help, a real TOI scan, GUI launch) on the frozen build.
hiddenimports = []

a = Analysis(
    ["toi_gui.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["black", "isort", "ruff", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_BUILD_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=USE_UPX,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=USE_UPX,
    upx_exclude=[],
    name=APP_BUILD_NAME,
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name=(f"{APP_BUILD_NAME}.app"),
        icon=None,
        bundle_identifier="com.telegramtoi.app",
        info_plist={"NSHighResolutionCapable": True},
    )
