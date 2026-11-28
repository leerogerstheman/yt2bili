"""制造一个「心跳过期」场景，用于验证看门狗。"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

p = Path(r"F:\yt2bili\logs\heartbeat.json")
age = float(sys.argv[1]) if len(sys.argv) > 1 else 4000
p.write_text(json.dumps({
    "pid": 999999, "state": "ok", "detail": "测试",
    "cycles": 1, "errors": 0, "last_error": "",
    "interval_sec": 30,
    "updated_at": time.time() - age,
    "updated_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
    "started_at": time.time() - age,
}), encoding="utf-8")
print(f"已写入心跳文件，age={age:.0f}s")
