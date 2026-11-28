"""智能采集：把用户的一句话需求解析成可执行的检索条件。

用户可以像说话一样描述想找什么视频：

    「10天内的所有播放量超过1K的高达相关视频视频，上限20个」
    「最近一周点赞超过5000的 Python 教程，时长十分钟以上」
    「不要广告的炉石传说实况，最多5条」

解析分两层：

* **数字条件**（时间窗、播放量、数量、时长、排除词）—— 规则解析。
  这类条件必须精确，不能让模型自由发挥，所以走确定性规则。
* **主题与检索词** —— 交给 LLM 理解，顺手把中文主题翻成英文检索词
  （YouTube 的英文检索结果明显更多更准）。没配 LLM 就退化成
  「把描述里的数字短语剔掉，剩下的当主题」。

解析出来的 Intent 可以直接喂给 :func:`yt2bili.sources.discover_keywords`，
因为字段是一一对应的。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .log import get

log = get()

# 中文数字
_CN_DIGITS = {
    "零": 0, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9,
}

# 播放量单位
_VIEW_UNITS = {
    "k": 1000, "K": 1000, "千": 1000,
    "w": 10000, "W": 10000, "万": 10000,
    "m": 1000000, "M": 1000000, "百万": 1000000, "亿": 100000000,
}

# 时间单位 -> 天
_TIME_UNITS = {
    "小时": 1.0 / 24, "hour": 1.0 / 24, "hours": 1.0 / 24,
    "天": 1, "日": 1, "day": 1, "days": 1,
    "周": 7, "星期": 7, "week": 7, "weeks": 7,
    "月": 30, "个月": 30, "month": 30, "months": 30,
    "年": 365, "year": 365, "years": 365,
}

INTENT_PROMPT = (
    "你是一个视频检索助手。用户用自然语言描述想找什么视频，你要判断该用什么检索条件。\n"
    "硬性要求：\n"
    "1. 只输出 JSON 对象，不要任何解释或代码块标记：\n"
    "   {\"topic\": \"主题\", \"search_query\": \"英文检索词\", "
    "\"skip_keywords\": [\"要排除的词\"], \"reason\": \"一句话说明你的理解\"}\n"
    "2. search_query 用**英文**，1~4 个单词。YouTube 的英文检索结果明显更多更准。\n"
    "3. topic 只保留作品/领域本身（例如「高达」），"
    "不要包含时间、数量、播放量这类条件词。\n"
    "4. 描述里说了「不要XX」「排除XX」「除了XX」，把 XX 放进 skip_keywords。\n"
    "5. 作品名用通行英文原名（高达 -> Gundam，炉石传说 -> Hearthstone）。\n"
    "6. 只输出 JSON。"
)


def _num(text: str) -> int | None:
    """把「10」「十」「二十」都解析成整数。"""
    text = (text or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if not all(c in _CN_DIGITS or c == "十" for c in text):
        return None
    if "十" in text:
        left, _, right = text.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    total = 0
    for c in text:
        total = total * 10 + _CN_DIGITS[c]
    return total


def _scale(unit: str) -> int:
    return _VIEW_UNITS.get(unit, 1)


@dataclass
class Intent:
    """解析出来的检索意图。"""

    topic: str = ""                 # 中文主题
    search_query: str = ""          # 给 YouTube 的检索词（一般是英文）
    max_age_days: int = 0           # 只要最近多少天内的（0 = 不限）
    min_views: int = 0              # 播放量下限（0 = 不限）
    limit: int = 10                 # 最多取几条
    min_duration: int = 0           # 时长下限（秒）
    max_duration: int = 0           # 时长上限（秒）
    skip_keywords: list[str] = field(default_factory=list)
    source: str = ""                # 用户的原始描述
    reason: str = ""                # 解析说明（给人看）
    notes: list[str] = field(default_factory=list)   # 规则命中的原始片段

    def as_keyword_cfg(self, pool: int = 0) -> dict:
        """转成 sources.discover_keywords 认识的配置。"""
        return {
            "query": self.search_query or self.topic,
            "enabled": True,
            "limit": self.limit,
            # 服务端只能粗筛（今天/今年），精确的日期过滤在客户端做
            "window": "year",
            "min_views": self.min_views,
            "min_duration": self.min_duration,
            "max_duration": self.max_duration,
            "max_age_days": self.max_age_days,
            "skip_keywords": list(self.skip_keywords),
            "candidate_pool": pool or 0,
        }

    def describe(self) -> str:
        """人话版的解析结果。"""
        rows = []
        if self.topic:
            rows.append(f"主题：{self.topic}")
        if self.search_query and self.search_query != self.topic:
            rows.append(f"检索词：{self.search_query}")
        if self.max_age_days:
            rows.append(f"时间：最近 {self.max_age_days} 天内")
        if self.min_views:
            rows.append(f"播放量：≥ {self.min_views:,}")
        if self.min_duration:
            rows.append(f"时长：≥ {self.min_duration // 60} 分钟")
        if self.max_duration:
            rows.append(f"时长：≤ {self.max_duration // 60} 分钟")
        rows.append(f"数量：上限 {self.limit} 条")
        if self.skip_keywords:
            rows.append("排除：" + "、".join(self.skip_keywords))
        if self.reason:
            rows.append(f"理解：{self.reason}")
        return "\n".join(rows)


# ── 规则解析 ───────────────────────────────────────────────────────────

def _parse_age(text: str) -> tuple[int, list[str]]:
    """解析时间窗，返回 (天数, 命中的片段)。"""
    hits: list[str] = []

    # 「最近10天」「10天内」「过去一周」「last 3 days」
    pats = [
        r"(?:最近|近|过去|前)\s*([\d一二两三四五六七八九十]+)\s*(小时|天|日|周|星期|个月|月|年|hour|hours|day|days|week|weeks|month|months|year|years)",
        r"([\d一二两三四五六七八九十]+)\s*(小时|天|日|周|星期|个月|月|年|hour|hours|day|days|week|weeks|month|months|year|years)\s*(?:以内|之内|内|以前|之前|以内)",
        r"(?:last|past|previous|within|in the last|over the last)\s*([\d一二两三四五六七八九十]+)\s*(hour|hours|day|days|week|weeks|month|months|year|years)",
        r"(?:within|in)\s+(?:the\s+last\s+)?([\d一二两三四五六七八九十]+)\s*(hour|hours|day|days|week|weeks|month|months|year|years)",
    ]
    for pat in pats:
        for m in re.finditer(pat, text, re.I):
            n = _num(m.group(1))
            unit = m.group(2).lower()
            days = _TIME_UNITS.get(unit) or _TIME_UNITS.get(m.group(2))
            if n is None or not days:
                continue
            val = int(round(n * days))
            if val > 0:
                hits.append(m.group(0))
                return val, hits

    # 固定说法
    for kw, days in (
        ("今天", 1), ("今日", 1), ("24小时", 1), ("昨天", 2),
        ("本周", 7), ("这周", 7), ("这个星期", 7),
        ("本月", 30), ("这个月", 30), ("近一个月", 30),
        ("今年", 365), ("本年", 365),
        ("today", 1), ("this week", 7), ("this month", 30), ("this year", 365),
        ("past week", 7), ("past month", 30), ("past year", 365),
        ("last week", 7), ("last month", 30), ("last year", 365),
    ):
        if kw in text.lower():
            hits.append(kw)
            return days, hits
    return 0, hits


def _parse_views(text: str) -> tuple[int, list[str]]:
    """解析播放量下限。"""
    hits: list[str] = []
    low = text.lower()

    # 「超过1K」「大于 1000」「1万以上」「播放量超过5000」
    pats = [
        r"(?:超过|大于|高于|至少|不少于|多于|>|>=|≥|over|above|more than|at least)\s*(\d+(?:\.\d+)?)\s*([kKwWmM百万亿]?)",
        r"(\d+(?:\.\d+)?)\s*([kKwWmM百万亿])\s*(?:的)?(?:播放|观看|点击)?量?\s*(?:以上|起|以上|\+)",
        r"(?:播放量|观看量|点击量|views?)\s*(?:超过|大于|至少|>|≥|over)\s*(\d+(?:\.\d+)?)\s*([kKwWmM百万亿]?)",
    ]
    for pat in pats:
        for m in re.finditer(pat, low, re.I):
            try:
                base = float(m.group(1))
            except ValueError:
                continue
            unit = m.group(2)
            val = int(base * _scale(unit))
            if val > 0:
                hits.append(m.group(0).strip())
                return val, hits
    return 0, hits


def _parse_limit(text: str) -> tuple[int, list[str]]:
    """解析数量上限。"""
    hits: list[str] = []
    pats = [
        r"(?:上限|最多|不超过|不多于|限制在|只要|给我|来|取)\s*(\d+)\s*(?:个|条|支|部|款|集)?",
        r"(?:前|top)\s*(\d+)",
        r"(?:limit|max|up to)\s*(?:to)?\s*(\d+)",
    ]
    for pat in pats:
        for m in re.finditer(pat, text, re.I):
            n = _num(m.group(1))
            if n and 0 < n <= 200:
                hits.append(m.group(0).strip())
                return n, hits
    return 0, hits


def _parse_duration(text: str) -> tuple[int, int, list[str]]:
    """解析时长上下限（秒）。"""
    hits: list[str] = []
    lo = hi = 0
    # 「半小时」这种说法先换成数字
    text = re.sub(r"半\s*小时", "30分钟", text)
    num = r"([\d一二两三四五六七八九十]+)"
    for m in re.finditer(num + r"\s*(小时|分钟|分)\s*(?:以上|起|不短于|\+)", text):
        n = _num(m.group(1))
        if not n:
            continue
        unit = 3600 if m.group(2) == "小时" else 60
        lo = max(lo, n * unit)
        hits.append(m.group(0))
    for m in re.finditer(num + r"\s*(小时|分钟|分)\s*(?:以内|以下|之下|之内|内)", text):
        n = _num(m.group(1))
        if not n:
            continue
        unit = 3600 if m.group(2) == "小时" else 60
        hi = hi or (n * unit)
        hits.append(m.group(0))
    return lo, hi, hits


def _parse_excludes(text: str) -> tuple[list[str], list[str]]:
    """解析排除词。"""
    hits: list[str] = []
    out: list[str] = []
    for m in re.finditer(r"(?:不要|排除|除了|去掉|去掉含有|不含)\s*([^\s，,。；;的]{1,12})", text):
        out.append(m.group(1))
        hits.append(m.group(0))
    for m in re.finditer(r"(?:exclude|without)\s+([\w一-鿿]{1,12})", text, re.I):
        out.append(m.group(1))
        hits.append(m.group(0))
    return out, hits


def parse_rules(text: str) -> dict:
    """纯规则解析，不碰 LLM。"""
    age, age_hits = _parse_age(text)
    views, view_hits = _parse_views(text)
    limit, limit_hits = _parse_limit(text)
    d_lo, d_hi, d_hits = _parse_duration(text)
    excl, excl_hits = _parse_excludes(text)
    return {
        "max_age_days": age,
        "min_views": views,
        "limit": limit,
        "min_duration": d_lo,
        "max_duration": d_hi,
        "skip_keywords": excl,
        "notes": age_hits + view_hits + limit_hits + d_hits + excl_hits,
    }


def _strip_conditions(text: str, notes: list[str]) -> str:
    """把条件短语从描述里剔掉，剩下的当主题。"""
    out = text
    for frag in sorted(notes, key=len, reverse=True):
        out = out.replace(frag, " ")
    out = re.sub(r"[，,。.；;！!？?]+", " ", out)
    out = re.sub(r"\b(all|of|videos?|the|with|over|more than|at least|up to|top|limit)\b",
                 " ", out, flags=re.I)
    out = re.sub(r"(相关的|相关|所有|全部|一些|视频|影片)\s*$", " ", out)
    out = re.sub(r"\s+", " ", out).strip(" 　,，。的")
    return out


def parse_intent(text: str, llm: Any = None) -> Intent:
    """把一句话需求解析成 Intent。"""
    text = (text or "").strip()
    rules = parse_rules(text)
    intent = Intent(
        max_age_days=rules["max_age_days"],
        min_views=rules["min_views"],
        limit=rules["limit"] or 10,
        min_duration=rules["min_duration"],
        max_duration=rules["max_duration"],
        skip_keywords=list(rules["skip_keywords"]),
        source=text,
        notes=list(rules["notes"]),
    )

    topic = _strip_conditions(text, rules["notes"])
    intent.topic = topic

    if llm:
        payload = {
            "topic": topic,
            "search_query": "",
            "skip_keywords": intent.skip_keywords,
            "reason": "",
        }
        content = llm._chat([
            {"role": "system", "content": INTENT_PROMPT},
            {"role": "user", "content": (
                f"用户描述：{text}\n\n"
                f"规则已解析出的条件：{json_dumps(rules)}\n"
                f"规则剔除条件后剩下的主题：{topic}\n"
                "请给出 topic 和英文 search_query。"
            )},
        ])
        data = _parse_obj(content)
        if data:
            intent.topic = str(data.get("topic") or topic).strip()
            intent.search_query = str(data.get("search_query") or "").strip()
            intent.reason = str(data.get("reason") or "").strip()
            extra = data.get("skip_keywords") or []
            if isinstance(extra, list):
                for t in extra:
                    t = str(t).strip()
                    if t and t not in intent.skip_keywords:
                        intent.skip_keywords.append(t)
    else:
        intent.reason = "（未配置 LLM，主题由规则提取）"

    if not intent.search_query:
        intent.search_query = intent.topic
    if not intent.topic:
        intent.topic = intent.search_query
    return intent


def json_dumps(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False)


def _parse_obj(content: Any) -> dict | None:
    if not content:
        return None
    from .llm import _parse_json_object

    return _parse_json_object(str(content))
