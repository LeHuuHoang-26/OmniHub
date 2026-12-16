# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir spec for OmniHub Desktop (fast cold start, zero %TEMP% extraction clutter)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).resolve().parent

datas = [
    (str(ROOT / "web"), "web"),
    (str(ROOT / "assets"), "assets"),
    (str(ROOT / "modules" / "lumiscan" / "static"), "modules/lumiscan/static"),
    (str(ROOT / "modules" / "telegram" / "static"), "modules/telegram/static"),
]
binaries = []

for pkg in ("webview", "rapidocr"):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

for pkg in ("onnxruntime", "webview"):
    try:
        binaries += collect_dynamic_libs(pkg)
    except Exception:
        pass

hiddenimports = [
    "hub_app",
    "ui_window",
    "workers.ocr_worker",
    "workers.snip_tool",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "pystray._win32",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "clr",
    "pythonnet",
    "websockets",
    "cryptg",
    "yt_dlp",
    "aiohttp",
    "openpyxl",
    "bs4",
]
try:
    hiddenimports += collect_submodules("modules")
except Exception:
    pass

a = Analysis(
    [str(ROOT / "omnihub.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest",
        "matplotlib",
        "scipy",
        "IPython",
        "jupyter",
        "notebook",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="OmniHub",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "assets" / "omnihub.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="OmniHub",
)
