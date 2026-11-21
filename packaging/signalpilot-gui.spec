# PyInstaller spec — build on the SAME OS you target (Windows on Windows, Linux on Linux).
#   pip install pyinstaller
#   pip install -e ".[exchange]"
#   pyinstaller packaging/signalpilot-gui.spec
#
# Output: dist/signalpilot-gui[.exe] — starts the local web GUI (paper default).

from PyInstaller.utils.hooks import collect_all

block_cipher = None
datas = [
    ("signalpilot/gui/templates", "signalpilot/gui/templates"),
    ("signalpilot/gui/static", "signalpilot/gui/static"),
    ("signalpilot/gui/locales", "signalpilot/gui/locales"),
]
hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
]

a = Analysis(
    ["packaging/gui_entry.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="signalpilot-gui",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
)
