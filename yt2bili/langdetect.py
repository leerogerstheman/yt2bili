"""语言判定：区分中文 / 日文 / 英文。

为什么不能「有汉字就是中文」：
日文也用汉字（「时报の黒騎士」里就有汉字），只按汉字判会把日文视频全挡掉。

所以看**假名**：平假名/片假名是日文独有的。
  · 有假名            → 日文
  · 没假名、汉字比拉丁多 → 中文（中文标题汉字占主导）
  · 拉丁字母主导      → 英文（哪怕夹一两个汉字，比如「Hololive 中文直播」也是英文内容）

判定只用**标题**：频道名/简介是中文不代表内容是中文
（「差评硬件部」做的是英文评测），用标题判断才准。
"""
from __future__ import annotations

import re
from typing import Iterable

# 平假名 + 片假名
_KANA = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")
# 汉字（含中日韩统一表意文字 + 扩展A + 兼容表意文字）
_HAN = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")
# 拉丁字母（数字不算 —— 纯数字标题说不上是哪种语言）
_LATIN = re.compile(r"[A-Za-z]")
_DIGIT = re.compile(r"[0-9]")
# 中文里常见、日文里也有的标点… 算了，中文标点只在判定中文时加权用
_ZH_PUNCT = re.compile(r"[，。！？；：、（）【】《》“”‘’…—～「」]")
# 用来找「首/尾的汉字」时跳过的标点
_SKIP_PUNCT = re.compile(r"^[\s\W_]+|[\s\W_]+$")

LANG_ZH = "zh"
LANG_JA = "ja"
LANG_EN = "en"
LANG_OTHER = "other"

LANG_NAMES = {
    LANG_ZH: "中文",
    LANG_JA: "日文",
    LANG_EN: "英文",
    LANG_OTHER: "其他",
}


def _edge_is_han(title: str) -> bool:
    """标题的首字或尾字是不是汉字。

    中文标题的汉字往往在**两端**（「华为Mate 90 Pro Max 评测」——
    开头「华为」结尾「评测」，中间才是英文型号）。
    这是区分「中文标题夹英文型号」和「英文标题夹中文说明」的关键。
    """
    t = _SKIP_PUNCT.sub("", title.strip())
    if not t:
        return False
    if _HAN.match(t[0]) or _HAN.match(t[-1]):
        return True
    return False


def title_lang(title: str) -> str:
    """判断标题主要是哪种语言。返回 zh / ja / en / other。"""
    t = str(title or "")
    if not t.strip():
        return LANG_OTHER

    kana = len(_KANA.findall(t))
    han = len(_HAN.findall(t))
    latin = len(_LATIN.findall(t))
    zh_punct = len(_ZH_PUNCT.findall(t))

    if kana == 0 and han == 0 and latin == 0:
        return LANG_OTHER

    total = kana + han + latin

    # 有假名 → 日文。纯汉字的日文标题很少（「東方」这种本来也该放行）。
    if kana >= 1 and kana * 100 >= total * 8:
        return LANG_JA

    if han >= 1:
        # 中文：汉字 >= 2 个，且满足下面任一条
        #   · 首/尾是汉字（「华为…评测」这种中英混排）
        #   · 有中文标点（「…！續航散熱表現如何？」）
        #   · 汉字占比够高（30% 以上）
        # 只有一个汉字时多半是英文标题里夹带的，放行。
        if han >= 2:
            if (zh_punct >= 1
                    or _edge_is_han(t)
                    or han * 100 >= (han + latin) * 30):
                return LANG_ZH
        return LANG_EN if latin else LANG_OTHER

    if latin >= 1:
        return LANG_EN
    return LANG_OTHER


def normalize_langs(raw: Iterable[str] | str | None) -> list[str]:
    """把配置里的语言列表规整成 ['en','ja'] 这种。空 = 不限制。"""
    if isinstance(raw, str):
        parts = [p for p in re.split(r"[,，;；\s]+", raw) if p]
    else:
        parts = [str(p).strip() for p in (raw or []) if str(p).strip()]
    out: list[str] = []
    for p in parts:
        p = p.lower()
        alias = {"cn": LANG_ZH, "chinese": LANG_ZH, "zh-cn": LANG_ZH,
                 "zh-hans": LANG_ZH, "jp": LANG_JA, "japanese": LANG_JA,
                 "en": LANG_EN, "english": LANG_EN}
        p = alias.get(p, p)
        if p in (LANG_ZH, LANG_JA, LANG_EN):
            if p not in out:
                out.append(p)
    return out


def check_title_lang(title: str, allowed: list[str]) -> str | None:
    """标题语言不在白名单里就返回原因，在白名单/不限就返回 None。

    「其他」语言（纯符号、纯数字、夹带汉字的英文标题）一律放行 ——
    宁可多搬一条，也不误伤。
    """
    if not allowed:
        return None
    lang = title_lang(title)
    if lang == LANG_OTHER:
        return None
    if lang in allowed:
        return None
    want = "、".join(LANG_NAMES.get(x, x) for x in allowed)
    return f"标题是{LANG_NAMES.get(lang, lang)}（只搬{want}）"


def check_meta_lang(language: str, allowed: list[str]) -> str | None:
    """yt-dlp 元数据里的音轨语言不在白名单就返回原因。

    这是标题判定的兜底：标题是英文、内容其实是中文的情况靠它挡。
    """
    if not allowed:
        return None
    lang = str(language or "").strip().lower()
    if not lang:
        return None
    if lang.startswith("zh") or lang in ("cn", "chinese", "yue", "cmn"):
        if LANG_ZH not in allowed:
            want = "、".join(LANG_NAMES.get(x, x) for x in allowed)
            return f"音轨语言是中文（{language}，只搬{want}）"
        return None
    if lang.startswith("ja"):
        if LANG_JA not in allowed:
            want = "、".join(LANG_NAMES.get(x, x) for x in allowed)
            return f"音轨语言是日文（{language}，只搬{want}）"
        return None
    if lang.startswith("en"):
        return None if LANG_EN in allowed else None
    return None
