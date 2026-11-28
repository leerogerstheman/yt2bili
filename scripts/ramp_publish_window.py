"""把投稿窗口每天往前挪 2 小时，直到回到正常值。

背景（2026-11-02）：账号被 B 站限流后逐步恢复，用户要求
   11-03 11:00 → 11-04 09:00 → 11-05 07:00 → 11-06 05:00（正常值）
每天往前挪两小时，避免短时间内集中投稿。

由计划任务 `yt2bili-ramp-window` 每天 03:00 跑一次（在 04:00 守护进程启动之前），
只改 `upload.publish_hours` 的起始时间，结束时间保持不动。

幂等：同一天跑多次只生效一次（状态记在 logs/publish_window_state.json）。
到点之后（起始时间已经是 05:00）什么都不做。
"""
from __future__ import annotations

import json
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config.yaml"
STATE = ROOT / "logs" / "publish_window_state.json"
LOG = ROOT / "logs" / "publish_window.log"

NORMAL_START_HOUR = 5      # 正常值：05:00 开始投
STEP_HOURS = 2             # 每天往前挪 2 小时


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    day = time.strftime("%Y-%m-%d")

    state = {}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state = {}
    if state.get("applied") == day:
        log(f"今天（{day}）已经调整过，跳过")
        return 0

    text = CONFIG.read_text(encoding="utf-8")
    m = re.search(r'(?m)^(\s*publish_hours:\s*)"([^"]*)"', text)
    if not m:
        log("配置里找不到 publish_hours，退出")
        return 2
    cur = m.group(2).strip()
    if not cur:
        log("publish_hours 是空的（不限时段），不用调")
        return 0

    try:
        start_s, end_s = cur.split("-", 1)
        start_h = int(start_s.split(":")[0])
        start_m = int(start_s.split(":")[1])
    except Exception:  # noqa: BLE001
        log(f"publish_hours 格式看不懂：{cur!r}")
        return 2

    if start_h <= NORMAL_START_HOUR:
        log(f"当前 {cur} 已经是正常值（{NORMAL_START_HOUR:02d}:00 或更早），不再调整")
        STATE.write_text(json.dumps({"applied": day, "window": cur}), encoding="utf-8")
        return 0

    new_h = start_h - STEP_HOURS
    if new_h < NORMAL_START_HOUR:
        new_h = NORMAL_START_HOUR
    new_start = f"{new_h:02d}:{start_m:02d}"
    new_val = f"{new_start}-{end_s}"

    backup = CONFIG.with_suffix(f".yaml.bak-window-{day}")
    shutil.copy2(CONFIG, backup)
    text2 = text[:m.start(2)] + new_val + text[m.end(2):]
    CONFIG.write_text(text2, encoding="utf-8")
    STATE.write_text(json.dumps({"applied": day, "window": new_val}), encoding="utf-8")
    log(f"投稿窗口 {cur} -> {new_val}（备份 {backup.name}）")
    if new_val.startswith(f"{NORMAL_START_HOUR:02d}:"):
        log("已经回到正常值，明天起这个任务就是空转（可以直接停掉）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
