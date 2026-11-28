# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置 —— 图形版（双击打开 Web 控制台，无黑框）。

产出: dist/yt2bili-ui/yt2bili-ui.exe
"""
import os
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve()
sys.path.insert(0, str(ROOT))

EXCLUDES = [
    "torch", "torchvision", "torchaudio", "tensorflow", "jax", "flax",
    "transformers", "tokenizers", "datasets", "accelerate",
    "scipy", "pandas", "matplotlib", "IPython", "jupyter", "notebook",
    "pytest", "setuptools", "pip", "wheel",
    "triton", "nvidia", "onnxruntime",
    "faster_whisper", "soundfile", "librosa",
]

HIDDEN_IMPORTS = [
    "yt2bili", "yt2bili.runtime", "yt2bili.sections",
    "yt2bili.proxy_conf",
    "yt2bili.web", "yt2bili.web.server",
    "bilibili_api", "bilibili_api.video", "bilibili_api.video_uploader",
    "bilibili_api.utils.Credential", "bilibili_api.utils.network",
    "aiohttp", "qrcode", "yaml", "ruamel.yaml", "requests",
    "numpy", "PIL.Image", "PIL.ImageDraw", "qrcode.image.pil",
]

datas = [(str(ROOT / "yt2bili" / "web" / "static"), "yt2bili/web/static")]

a = Analysis(
    [str(ROOT / "yt2bili" / "ui_main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="yt2bili-ui",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="yt2bili-ui",
)
