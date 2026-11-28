"""精确模拟：从当前状态出发，连续几天跑 04:00-12:00，看每天能投多少。

用**真实投递时间戳**算滚动 24 小时窗口的占用和滑出 ——
B 站是滚动窗口，昨天 04:00-13:45 投的稿还占着位置，
「每天投 44 条」能不能落地，得算出来而不是拍脑袋。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.config import Config  # noqa: E402

CFG = Config.load()
MANIFEST = Path(CFG.get("cleanup.manifest"))
ROLL_LIMIT = int(CFG.get("upload.rolling_24h_limit") or 0)
QUOTA = ROLL_LIMIT   # 总量上限就是滚动窗口上限
PER_SECTION = 0
SECTIONS = 4
RATE_PER_MIN = 5.5 / 60.0     # 实测 5.5 条/小时
MIN_GAP = 4.0                 # 两次投稿最小间隔（分钟）


def load_history() -> list[datetime]:
    out: list[datetime] = []
    for line in MANIFEST.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if r.get("deleted"):
            continue
        ts = str(r.get("published_at") or "")[:19]
        try:
            out.append(datetime.strptime(ts, "%Y-%m-%d %H:%M:%S"))
        except Exception:  # noqa: BLE001
            continue
    return sorted(out)


def occ_at(history: list[datetime], t: datetime) -> int:
    lo = t - timedelta(hours=24)
    return sum(1 for ts in history if lo <= ts <= t)


def main() -> int:
    history = load_history()
    y = datetime(2026, 10, 25)
    yr = [t for t in history if t.date() == y.date()]
    before4 = [t for t in yr if t < y.replace(hour=4)]
    after4 = [t for t in yr if t >= y.replace(hour=4)]

    print(f"本地有效投稿记录 {len(history)} 条")
    print(f"10-25 投了 {len(yr)} 条：04:00 前 {len(before4)} 条，"
          f"04:00 后 {len(after4)} 条（{yr[0]:%H:%M} ~ {yr[-1]:%H:%M}）")
    print(f"滚动上限 {ROLL_LIMIT}   栏目配额 {PER_SECTION} × {SECTIONS} = {QUOTA} 条")
    print()
    print("=" * 72)
    print("连续 6 天的推演（每天 04:00-12:00，速率 5.5 条/小时，间隔 ≥4 分钟）")
    print("=" * 72)
    print(f"  {'日期':<12} {'04:00占用':>9} {'本轮投出':>9} {'12:00占用':>9}  说明")

    for day in range(6):
        d0 = datetime(2026, 10, 26, 4, 0) + timedelta(days=day)
        d1 = d0 + timedelta(hours=20)   # 04:00-24:00
        start_occ = occ_at(history, d0)
        posted = 0
        blocked = 0
        # 投放节奏按**实测速率**走（5.5 条/小时），不是 min_interval：
        # 4 分钟间隔是 B 站那侧的硬门槛，但真正的瓶颈是处理耗时
        # （单条端到端 11.5 分钟、2 线程并行）。
        step = 60.0 / (RATE_PER_MIN * 60.0)      # 分钟/条
        k = 0
        while True:
            t = d0 + timedelta(minutes=k * step)
            if t >= d1:
                break
            if posted >= QUOTA:                  # 栏目配额拦住
                break
            if occ_at(history, t) < ROLL_LIMIT:
                history.append(t)
                posted += 1
            else:
                blocked += 1
            k += 1
        end_occ = occ_at(history, d1)
        note = ""
        if posted < QUOTA:
            note = f"⚠️ 只投 {posted} 条（撞限流 {blocked} 次）"
        else:
            note = f"✅ 投满 {posted} 条" + (f"，撞限流 {blocked} 次" if blocked else "")
        print(f"  {d0:%m-%d %H:%M}  {start_occ:>7} 条 {posted:>7} 条 {end_occ:>7} 条  {note}")

    print()
    print("说明：")
    print("  · 04:00 占用 = 那时滚动 24 小时窗口里已经有多少条（昨天的稿还占着位置）")
    print("  · 滑出是自动的：昨天同一时刻投的稿，24 小时后自然出窗口")
    print("  · 「撞限流」指 B 站会拒 —— 所以每轮实际能投的条数会被窗口卡住")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
