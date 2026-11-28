"""预下载 Whisper 模型（走 hf-mirror 镜像）。

Usage: python fetch_model.py [model_id]
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

MIRROR = os.environ.get("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_ENDPOINT", MIRROR)
# 镜像站不支持 xet 的 CAS 协议（401），关掉走普通 HTTP
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

from huggingface_hub import snapshot_download  # noqa: E402

ALLOW = [
    "*.json", "*.txt", "*.model", "*.spm", "*.safetensors", "*.bin", "*.tiktoken",
    "tokenizer*", "preprocessor_config.json", "generation_config.json",
]


def main() -> int:
    model = sys.argv[1] if len(sys.argv) > 1 else "openai/whisper-large-v3-turbo"
    print(f"HF_ENDPOINT = {MIRROR}")
    print(f"下载模型: {model}", flush=True)
    t0 = time.time()
    path = snapshot_download(
        model,
        allow_patterns=ALLOW,
        max_workers=4,
        resume_download=True,
    )
    size = sum(f.stat().st_size for f in Path(path).rglob("*") if f.is_file())
    print(f"完成: {path}  ({size/1024/1024:.0f} MB, {time.time()-t0:.0f}s)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
