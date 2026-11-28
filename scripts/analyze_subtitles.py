"""分析生成的字幕质量：时长分布、字数分布、短碎片占比。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

p = Path(sys.argv[1] if len(sys.argv) > 1
         else r"F:\yt2bili\work\wngNfL3N7XU\subtitle.json")
data = json.loads(p.read_text(encoding="utf-8"))
body = data["body"]

durs = [round(b["to"] - b["from"], 2) for b in body]
lens = [len(b["content"]) for b in body]
total = durs and sum(durs) or 0

print(f"总条数: {len(body)}")
print(f"时间跨度: {sum(b['to'] for b in body[:1]):.0f}s ~ {body[-1]['to']:.0f}s")
print()
print("时长分布:")
buckets = [("<1.5s", 0, 1.5), ("1.5-3s", 1.5, 3), ("3-5s", 3, 5),
           ("5-8s", 5, 8), (">8s", 8, 1e9)]
for name, lo, hi in buckets:
    n = sum(1 for d in durs if lo <= d < hi)
    print(f"  {name:<8} {n:>4} 条  {n/len(body)*100:5.1f}%")
print()
print("字数分布:")
for name, lo, hi in [("≤5字", 0, 6), ("6-12字", 6, 13), ("13-24字", 13, 25),
                      (">24字", 25, 1e9)]:
    n = sum(1 for x in lens if lo <= x < hi)
    print(f"  {name:<8} {n:>4} 条  {n/len(body)*100:5.1f}%")
print()
short = [b for b in body if (b["to"] - b["from"]) < 1.5]
print(f"过短(<1.5s)条数: {len(short)}  平均时长 {sum(durs)/len(durs):.2f}s")
print()
print("最长的 5 条:")
for b in sorted(body, key=lambda x: -(x["to"] - x["from"]))[:5]:
    print(f"  {b['to']-b['from']:5.2f}s  {b['content'][:60]}")
print()
print("最短的 8 条:")
for b in sorted(body, key=lambda x: (x["to"] - x["from"]))[:8]:
    print(f"  {b['to']-b['from']:5.2f}s  {b['content'][:40]}")
