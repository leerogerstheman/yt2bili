"""智能采集：自然语言意图解析的单测。

覆盖：
  · 时间窗（10天内 / 最近一周 / 最近十天 / last 3 days / this month）
  · 播放量（超过1K / 大于1000 / 1万以上 / over 5k views）
  · 数量上限（上限20个 / 最多5条 / top 10）
  · 时长（十分钟以上 / 半小时以内）
  · 排除词（不要XX / exclude XX）
  · 主题提取 + 与 LLM 的配合

Usage: python scripts/test_intent.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.intent import parse_intent, parse_rules  # noqa: E402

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


class FakeLLM:
    def __init__(self, topic="高达", query="Gundam", reason="理解无误"):
        self.topic = topic
        self.query = query
        self.reason = reason
        self.calls = []

    def _chat(self, messages):
        self.calls.append(messages)
        return json.dumps({
            "topic": self.topic,
            "search_query": self.query,
            "skip_keywords": [],
            "reason": self.reason,
        }, ensure_ascii=False)


def main() -> int:
    print("\n[1] 用户原话（本次实测的那句）")
    text = "10天内的所有播放量超过1K的高达相关视频视频，上限20个"
    r = parse_rules(text)
    check("时间窗 = 10 天", r["max_age_days"] == 10, str(r["max_age_days"]))
    check("播放量下限 = 1000", r["min_views"] == 1000, str(r["min_views"]))
    check("数量上限 = 20", r["limit"] == 20, str(r["limit"]))
    check("没有时长限制", r["min_duration"] == 0 and r["max_duration"] == 0)

    print("\n[2] 时间窗的各种说法")
    cases = [
        ("最近一周的科技视频", 7),
        ("最近10天的科技视频", 10),
        ("10天内的视频", 10),
        ("最近三十天", 30),
        ("最近三个月", 90),
        ("最近十天", 10),
        ("今天的视频", 1),
        ("本周的视频", 7),
        ("本月的视频", 30),
        ("今年的视频", 365),
        ("last 3 days of tech videos", 3),
        ("videos from the past week", 7),
        ("this month videos", 30),
    ]
    for text, want in cases:
        got = parse_rules(text)["max_age_days"]
        check(f"「{text}」-> {want} 天", got == want, f"实际 {got}")

    print("\n[3] 播放量的各种说法")
    cases = [
        ("播放量超过1K", 1000),
        ("播放量超过 1k", 1000),
        ("播放量大于1000", 1000),
        ("播放量至少5000", 5000),
        ("播放量1万以上", 10000),
        ("播放量超过1万", 10000),
        ("views over 10k", 10000),
        ("超过 2.5k 播放", 2500),
        ("不少于3万播放", 30000),
    ]
    for text, want in cases:
        got = parse_rules(text)["min_views"]
        check(f"「{text}」-> {want}", got == want, f"实际 {got}")

    print("\n[4] 数量上限")
    for text, want in [
        ("上限20个", 20), ("最多5条", 5), ("只要10个", 10), ("top 15", 15),
        ("给我来 8 条", 8), ("limit 12", 12),
    ]:
        got = parse_rules(text)["limit"]
        check(f"「{text}」-> {want}", got == want, f"实际 {got}")

    print("\n[5] 时长")
    r = parse_rules("时长十分钟以上的视频")
    check("十分钟以上 -> 600 秒", r["min_duration"] == 600, str(r["min_duration"]))
    r = parse_rules("半小时以内的视频")
    check("半小时以内 -> 1800 秒", r["max_duration"] == 1800, str(r["max_duration"]))
    r = parse_rules("2小时以上的教程")
    check("2小时以上 -> 7200 秒", r["min_duration"] == 7200, str(r["min_duration"]))

    print("\n[6] 排除词")
    r = parse_rules("不要广告的炉石传说视频")
    check("排除词抽到了", "广告" in r["skip_keywords"], str(r["skip_keywords"]))
    r = parse_rules("exclude trailers of gundam")
    check("英文排除词", "trailers" in r["skip_keywords"], str(r["skip_keywords"]))

    print("\n[7] 主题提取（没有 LLM 时）")
    intent = parse_intent("10天内的所有播放量超过1K的高达相关视频视频，上限20个")
    check("主题是「高达」", "高达" in intent.topic, repr(intent.topic))
    check("没有 LLM 时检索词=主题", intent.search_query == intent.topic)
    check("数量上限 20", intent.limit == 20)

    print("\n[8] 有 LLM 时")
    llm = FakeLLM()
    intent = parse_intent("10天内的所有播放量超过1K的高达相关视频视频，上限20个", llm=llm)
    check("主题来自 LLM", intent.topic == "高达", repr(intent.topic))
    check("检索词翻成英文", intent.search_query == "Gundam", repr(intent.search_query))
    check("条件仍然由规则决定（不被 LLM 带偏）", intent.max_age_days == 10)
    check("播放量仍然精确", intent.min_views == 1000)
    check("上限仍然是 20", intent.limit == 20)
    check("调了一次 LLM", len(llm.calls) == 1)

    print("\n[9] 关键字配置")
    cfg = intent.as_keyword_cfg(pool=80)
    check("query 用检索词", cfg["query"] == "Gundam")
    check("limit 传下去", cfg["limit"] == 20)
    check("min_views 传下去", cfg["min_views"] == 1000)
    check("max_age_days 传下去", cfg["max_age_days"] == 10)
    check("候选池传下去", cfg["candidate_pool"] == 80)

    print("\n[10] 描述给人看的解析结果")
    txt = intent.describe()
    check("包含主题", "高达" in txt)
    check("包含时间", "10 天" in txt)
    check("包含播放量", "1,000" in txt)
    check("包含上限", "20 条" in txt)

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
