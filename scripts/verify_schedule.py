"""验证新的运行策略：8 小时窗口 + 4 栏目各 11 条 + 留 11 条给用户手动。

要确认三件事：
  1. active_hours "04:00-12:00" 解析正确，窗口内放行、窗口外拦住
  2. 滚动 24 小时窗口的稳态占用（模拟每天投 44 条，看峰值会不会撞 55）
  3. 栏目配额 = 44 条/天，B 站上限 55 → 余额 11 条
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import ratelimit, sections  # noqa: E402
from yt2bili.config import Config  # noqa: E402

cfg = Config.load()

print("=" * 66)
print("1) 运作时段")
print("=" * 66)
spec = cfg.get("daemon.active_hours")
print(f"  配置值: {spec!r}")
ok = True
for hhmm, want in (("04:00", True), ("06:30", True), ("11:59", True),
                   ("12:00", False), ("03:59", False), ("15:00", False),
                   ("23:30", False)):
    t = datetime(2026, 10, 26, int(hhmm[:2]), int(hhmm[3:]))
    got = ratelimit.in_windows(t.hour + t.minute/60, ratelimit.parse_windows(spec))
    flag = "✅" if got == want else "❌"
    if got != want:
        ok = False
    print(f"  {flag} {hhmm}  在窗口内={got}（期望 {want}）")
print(f"  跨零点也能用: ", end="")
t = datetime(2026, 10, 26, 1, 0)
got = ratelimit.in_windows(t.hour + t.minute/60, ratelimit.parse_windows("23:00-02:00"))
print(f"✅ 01:00 在 23:00-02:00 内 = {got}" if got else "❌")

print()
print("=" * 66)
print("2) 栏目配额")
print("=" * 66)
rules = sections.load_rules(cfg)
tot = 0
for r in rules:
    print(f"  {r['name']:<16} daily_limit = {r['daily_limit']}")
    tot += r["daily_limit"]
print(f"  合计 = {tot} 条/天")

roll = int(cfg.get("upload.rolling_24h_limit") or 0)
print(f"  B 站滚动 24 小时上限 = {roll}")
print(f"  留给用户手动的余额 = {roll - tot} 条")
print(f"  自动占上限的 {tot/roll*100:.0f}%")

print()
print("=" * 66)
print("3) 滚动窗口稳态模拟：每天 04:00-12:00 投 44 条")
print("=" * 66)
# 模拟 10 天：每天 04:00-12:00 均匀投 44 条
per_day = tot
hours = 8
rate = per_day / hours          # 条/小时
window_h = 24
published: list[datetime] = []
day0 = datetime(2026, 10, 20, 4, 0)
for d in range(10):
    base = day0 + timedelta(days=d)
    for i in range(per_day):
        published.append(base + timedelta(hours=i / rate))
peak = 0
peak_at = None
for d in range(9, 13):
    for h in range(0, 24 * 4):
        t = day0 + timedelta(days=d, hours=h / 4)
        lo = t - timedelta(hours=window_h)
        n = sum(1 for p in published if lo <= p <= t)
        if n > peak:
            peak, peak_at = n, t
print(f"  每天投 {per_day} 条，集中在 {hours} 小时窗口内")
print(f"  模拟 10 天后，滚动 24 小时窗口内峰值 = {peak} 条  （{peak_at:%m-%d %H:%M}）")
print(f"  上限 {roll} → 峰值占用 {peak/roll*100:.0f}%，"
      f"永远不撞限流 ✅" if peak <= roll else f"  ❗会撞限流（峰值 {peak} > {roll}）")
print(f"  手动余额 = {roll - peak} 条随时可用")

print()
print("=" * 66)
print("4) 时间够不够")
print("=" * 66)
print(f"  窗口 {hours} 小时 × 实测 5.5 条/小时 = {hours*5.5:.0f} 条")
print(f"  需要投满 {per_day} 条 → {'够 ✅' if hours*5.5 >= per_day else '不够 ❌'}")
print(f"  理论最快（4 分钟最小间隔 = 15 条/小时）= {hours*15} 条")
print()
print("结论：" + ("✅ 配置自洽" if ok and peak <= roll else "❗ 有问题"))
