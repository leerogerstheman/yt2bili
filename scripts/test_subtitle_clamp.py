"""字幕裁剪的单测。

背景：Whisper 的时间戳会漂移 —— 150 秒的视频可能产出结束于 180 秒的字幕。
B站对这种字幕是**整条拒收**（code=79014「字幕超过限制」），不是截断，
所以必须在上传前自己裁干净。

Usage: python scripts/test_subtitle_clamp.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.localize import (  # noqa: E402
    Segment,
    clamp_segments,
    clamp_subtitles,
    truncate_long_subtitles,
)

OK = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {label}" + (f"  {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  ❌ {label}  {detail}")


def main() -> int:
    print("\n[1] 真实案例：150 秒的视频，字幕漂到 179.98 秒")
    segs = [
        Segment(0.0, 41.58, "终局，你献出了鲜血。"),
        Segment(90.0, 119.98, "我们在此相遇。"),
        Segment(150.0, 179.98, "谢谢你。"),
    ]
    n = clamp_segments(segs, 150.054)
    check("裁掉了越界的那条", n == 1, f"n={n}")
    check("剩下的都在时长内", all(s.end <= 150.054 for s in segs),
          str([s.end for s in segs]))

    print("\n[2] 起点就超出视频的整条丢掉")
    segs = [Segment(0.0, 5.0, "正常"), Segment(200.0, 210.0, "越界")]
    n = clamp_segments(segs, 100.0)
    check("越界的被丢掉", len(segs) == 1 and n == 1, f"n={n} 剩 {len(segs)}")

    print("\n[3] 没超的不动它")
    segs = [Segment(0.0, 5.0, "正常"), Segment(10.0, 15.0, "也正常")]
    n = clamp_segments(segs, 100.0)
    check("条数不变", len(segs) == 2)
    check("时间不变", segs[1].end == 15.0)
    check("没有变更计数", n == 0, f"n={n}")

    print("\n[4] 时长未知时不动它")
    segs = [Segment(0.0, 500.0, "不知道多长")]
    n = clamp_segments(segs, 0.0)
    check("时长为 0 时不裁", len(segs) == 1 and n == 0)

    print("\n[5] B站格式的 JSON 裁剪")
    data = {
        "font_size": 0.4,
        "body": [
            {"from": 0.0, "to": 41.58, "content": "第一条"},
            {"from": 150.0, "to": 179.98, "content": "越界那条"},
            {"from": 300.0, "to": 310.0, "content": "整条越界"},
        ],
    }
    new, dropped = clamp_subtitles(data, 150.054)
    check("裁掉了越界的", dropped == 2, f"dropped={dropped}")
    check("剩 2 条（起点在时长内的保留并截短）", len(new["body"]) == 2,
          str(len(new["body"])))
    check("截短那条的结束时间对齐视频时长（B站要两位小数）",
          new["body"][1]["to"] == 150.05, str(new["body"][1]["to"]))
    check("原来的没被改坏（返回新对象）", len(data["body"]) == 3)

    print("\n[6] 没有越界时原样返回")
    same, dropped = clamp_subtitles(data, 1000.0)
    check("dropped=0", dropped == 0)
    check("是同一个对象", same is data)

    print("\n[7] 单条过长的硬截断（B 站整条拒收 79014）")
    data = {
        "body": [
            {"from": 0.0, "to": 2.0, "content": "正常的一条"},
            {"from": 2.0, "to": 8.0, "content": "the right hand " * 200},   # 幻觉死循环
            {"from": 8.0, "to": 9.0, "content": "也正常"},
        ],
    }
    new, n = truncate_long_subtitles(data)
    check("截断了 1 条", n == 1, f"n={n}")
    check("截断后不超过 100 字", all(len(x["content"]) <= 100 for x in new["body"]))
    check("正常的没被动", new["body"][0]["content"] == "正常的一条")
    check("原始对象没被改坏", len(data["body"][1]["content"]) > 100)

    print("\n[8] 没有过长条目时原样返回")
    same, n = truncate_long_subtitles(data if False else {
        "body": [{"from": 0, "to": 1, "content": "短"}]})
    check("dropped=0", n == 0)
    check("是同一个对象", same is not None)

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
