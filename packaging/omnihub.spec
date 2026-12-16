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

# Bundle offline Vietnamese OCR recognizer (VieSVTR v7 ONNX, ~30 MB) without copying huge GGUF LLMs
viesvtr_onnx = ROOT / "models" / "viesvtr_v7.onnx"
if viesvtr_onnx.is_file():
    datas.append((str(viesvtr_onnx), "models"))

# Keep only RapidOCR config + the 3 PP-OCRv5/cls ONNX models OmniHub actually uses
# (excludes ~175 MB of unused PP-OCRv6/v3/v4 models from the distributable ZIP).
_RAPIDOCR_KEEP_MODELS = {
    ".gitkeep",
    "ch_PP-OCRv5_det_mobile.onnx",
    "latin_PP-OCRv5_rec_mobile.onnx",
    "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
}
try:
    datas += collect_data_files("webview")
except Exception:
    pass
try:
    for src, dst in collect_data_files("rapidocr"):
        src_path = Path(src)
        if src_path.suffix.lower() == ".onnx" and src_path.name not in _RAPIDOCR_KEEP_MODELS:
            continue
        datas.append((src, dst))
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
