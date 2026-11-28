"""官方频道 / 官方内容识别。

背景（2026-10-25）
------------------
用户反馈：「选取的视频里仍然有官方的内容，是 overwatch 相关的，被投诉锁定了」。

老实现 `sections.is_official_channel()` 只认两种形态：
  · 频道名归一化后与排除项**完全相等**
  · 或者频道名**以**排除项开头、后面跟「官方 / Official」这类尾巴

所以配置里写「Overwatch」根本挡不住真实频道名「PlayOverwatch」
（归一化后是 playoverwatch —— 既不相等，也不是「overwatch 开头 + 官方尾巴」）。
实测 10 条 Overwatch 相关里有 5 条是官方内容，**一条都没拦住**。

这里重做成**三层**判定：

第 1 层 精确层（零误伤，最可靠）
    频道 ID（UC 开头）/ @handle / 频道名 命中内置官方名单。
    这是唯一能同时做到「不漏」和「不误伤」的一层。

第 2 层 品牌 + 官方标志
    频道名拆词后**同时**命中品牌词和官方标志词
    （如「Arknights Official - Yostar」「原神-Genshin-公式」「GUNDAM CHANNEL INTL」）。
    只命中品牌词不算（那样会误伤 Gunpla Unc / Hearthstone Films 这类个人号）。

第 3 层 标题层
    标题本身就是官方物料（官方预告片 / official trailer / 予告番組 / 品牌 + 预告…）。
    这一层用来挡**个人 UP 转载的官方片源** —— 版权投诉主要就是这种来的。

名单是用户可扩展的（config.yaml）：
    filters.block_official_channels: true    # 总开关
    filters.official_channels: [...]          # 附加的 ID / @handle / 频道名
"""
from __future__ import annotations

import re
import unicodedata

# ── 第 1 层：官方频道 ID（UC 开头 24 位）──────────────────────────
# 来源：yt-dlp 搜索结果里的 channel_id + 频道页解析，逐个核对过。
OFFICIAL_IDS: frozenset[str] = frozenset({
    # 暴雪 / 动视
    "UClOf1XXinvZsy4wKPAkro2A",   # PlayOverwatch（@Blizzard 现在也指到它）
    "UCVia_crjzJylRmGq7SHTiaw",   # Hearthstone 官方
    "UC3GriadTkHBnfgd2UFETGOA",   # StarCraft 官方
    "UCIYdx-MXGD8CjyLfDCfS-cQ",   # Warcraft 官方
    "UCndA_76o4m_DMajGr84jC6Q",   # World of Warcraft 官方
    "UCZazROYfSdlhf7zdFbL-xCQ",   # Diablo 官方
    # ⚠️ 2026-11-01 移除了 UCkC7aJat8Bh4kz4hgx0Thdw（Blizzard Guides）：
    #    用户确认这是**玩家 clips 聚合频道**，不是暴雪官方。
    #    「Overwatch MOST VIEWED Twitch Clips of The Week」就是它做的，
    #    正是我们想要的那类集锦；把它当官方挡掉，等于把最好的来源掐死。
    # 米哈游
    "UCcum1rCJ5GJeQ_xv0xrohqg",   # Genshin Impact 官方
    "UCrzCIt5o0X88G9bCdrdbv6g",   # Honkai: Star Rail 官方
    "UC2PeMPA8PAOp-bynLoCeMLA",   # Honkai: Star Rail（另一个官方号）
    "UCAVR6Q0YgYa8xwz8rdg9Mrg",   # 原神-Genshin-公式
    "UC2SpC8rL9LaeQriE4YNdyzA",   # HoYoverse
    # 鹰角
    "UCsP_8F6G95gr7IlriHOnnDA",   # Arknights 官方
    "UCR0J2NYGuC8epsa1O4DMmXQ",   # Arknights Official - Yostar
    "UCHgbMCAmdjqCQy38-_KlODg",   # 明日方舟：終末地
    "UCS8h-BYYLYrscpSjQT3xTfw",   # Yostar
    # 厂商 / 发行商
    "UCejtUitnpnf8Be-v5NuDSLw",   # GUNDAM CHANNEL INTL
    "UC_ntXHv-XdKCD7CPynVvnQw",   # Bandai Namco Entertainment America
    "UCm4UYMFMVFKtZBi9uk4HSCg",   # Warhammer 40,000
    "UCnUzafAtfncBzTml2muIUEQ",   # アズールレーン
    "UCBSs9x2KzSLhyyA9IKct4YA",   # Netflix Anime
    "UCWOA1ZGywLbqmigxE4Qlvuw",   # Netflix Anime（另一个地区号）
    "UC1ZRevxBskfZ2HI-hgaAuxQ",   # Nintendo
    "UCBsbrudhKRrT9zs8iNOEjjw",   # PlayStation
    "UC2t5bjwHdUX4vM2g8TRDq5g",   # Riot Games
    "UCKqXGGXKuKZSMBVyLBfSiYw",   # Play Gameplay
    "UCDKOsemhPLrK4JnsZqkxHLA",   # SEGA
})

# ── 第 1 层：官方频道 @handle（小写，带 @）────────────────────────
OFFICIAL_HANDLES: frozenset[str] = frozenset({
    "@playoverwatch", "@blizzard", "@hearthstone",
    "@starcraft", "@warcraft", "@warcraftgame", "@diablo", "@overwatchgame",
    "@genshinimpact", "@honkaistarrail", "@hoyoverse", "@mihoyo",
    "@arknights", "@arknightsofficial", "@yostar", "@azurlane",
    "@gundamchannel", "@bandainamco", "@warhammer40000",
    "@netflixanime", "@nintendo", "@playstation", "@riotgames",
    "@playgameplay", "@sega",
})

# ── 第 1 层：官方频道名（归一化后完全相等）─────────────────────────
OFFICIAL_NAMES: frozenset[str] = frozenset({
    "playoverwatch",
    "playoverwatchandblizzardentertainment",
    "blizzardentertainment",
    # "blizzardguides" —— 2026-11-01 用户确认是玩家 clips 聚合号，不是官方，已移出
    "honkaistarrail",
    "原神genshin公式",
    "arknightsofficialyostar",
    "arknightsofficial",
    "gundamchannelintl",
    "bandainamcoentertainmentamerica",
    "warhammer40000",
    "warhammer40000andwarhammer",
    "netflixanime",
    "アズールレーン",
    "明日方舟終末地",
    # 繁体官方号（同一批号的繁中命名）
    "鬥陣特攻",
    "英雄聯盟",
    "爐石傳說",
    "魔獸世界",
    "星際公民",
    "原神",
    "hearthstone",
    "overwatch",
    "starcraft",
    "warcraft",
    "diablo",
    "genshinimpact",
    "hoyoverse",
    "sega",
    "nintendo",
    "playstation",
})

# ── 第 2 层：品牌词（只在同时命中官方标志词时才生效）────────────────
BRANDS: frozenset[str] = frozenset({
    # 暴雪系
    "overwatch", "hearthstone", "blizzard", "warcraft", "starcraft", "diablo",
    "暴雪", "守望先锋", "炉石", "炉石传说", "星际争霸", "魔兽世界",
    # 米哈游 / 鹰角
    "genshin", "mihoyo", "hoyoverse", "honkai", "arknights", "yostar",
    "原神", "崩坏", "星穹铁道", "崩铁", "明日方舟", "鹰角", "アズールレーン",
    # 手办 / 高达 / 其它厂商
    "gundam", "gunpla", "bandai", "namco", "warhammer",
    "高达", "万代", "战锤",
    "netflix", "sega", "nintendo", "playstation", "riotgames",
    "leagueoflegends", "valorant", "pokemon", "minecraft", "fortnite",
})

# ── 第 2 层：官方标志词（频道名里出现这些，多半是官方号）────────────
MARKERS: frozenset[str] = frozenset({
    "official", "官方", "公式", "officialchannel",
    "entertainment", "games", "corporation", "corp", "inc", "studio",
    "presents", "presenting", "channel", "animation", "pictures",
    "production", "worldwide", "global",
})

# ── 第 3 层：标题里的官方物料 ──────────────────────────────────────
# 「官方 + 物料」
_RE_OFFICIAL = re.compile(
    r"官方[^。！？!?）)]{0,8}"
    r"(预告|預告|宣传|宣傳|pv|片|发布|發布|动画|動畫|短片|teaser|trailer|announcement)",
    re.IGNORECASE,
)
# 独立成词的官方物料
_RE_STANDALONE = re.compile(
    r"(预告片|預告片|宣传片|宣傳片|公式番組|公式動画|公式pv|予告番組"
    r"|official\s+(trailer|teaser|announcement|gameplay\s*trailer)"
    r"|トレーラー"
    # 2026-11-17 补：这几类是真·官方物料，但旧正则漏判，结果被版权方删了
    # （11-12「《萤火虫之嫁》WEB预告」那条就是这么漏过去的）。
    r"|WEB\s*予告|WEB\s*预告|WEB版予告"
    r"|予告編|予告映像|特報"
    r"|本編映像|本編映像公開|本編映像特別公開"
    r"|ノンクレジット|ノンクレOP|ノンクレED"
    r"|第\s*\d+\s*話.{0,6}(期間限定配信|先行配信))",
    re.IGNORECASE,
)
# PV 独立成词（前后不能是英文字母或数字）
_RE_PV = re.compile(r"(?<![0-9A-Za-z])pv(?![0-9A-Za-z])", re.IGNORECASE)

# 品牌 + 物料 的组合（「WARHAMMER 40,000 2026新预告」这种）
_TITLE_BRANDS: tuple[str, ...] = (
    "overwatch", "hearthstone", "warcraft", "starcraft", "diablo",
    "genshin", "honkai", "arknights", "yostar", "mihoyo", "hoyoverse",
    "gundam", "bandai", "warhammer",
    "暴雪", "守望", "炉石", "星际争霸", "魔兽世界", "原神", "崩坏",
    "星穹铁道", "明日方舟", "高达", "万代", "战锤",
)
_RE_MATERIAL = re.compile(
    r"(预告|預告|宣传|宣傳|trailer|teaser|announcement|解禁|新情报)", re.IGNORECASE
)
# 「二次创作」标志：标题里出现这些，说明是**个人在做官方片源的解析/解说**，
# 不是官方片源本身 —— 不能当成官方物料（实测：
# 「...RG XARX-ZERO Trailer Analysis: The Biggest...」是个人号 SHINN 的解析视频）。
_RE_SECONDARY = re.compile(
    r"(解析|分析|解读|解说|评论|点评|考察|盘点|总结|感想|吐槽"
    r"|反应|反應|反応"                 # 中文「反应视频」/ 日文「反応」都算二次创作
    r"|実況|実況配信|解説|reaction|commentary|breakdown|analysis"
    r"|reaction\s*video)",
    re.IGNORECASE,
)

_NORM_STRIP = re.compile(
    r"[\s\-_·・.,，、:：;；!！?？'\"“”‘’()（）\[\]【】《》〈〉「」/\\|]+"
)
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_ACRONYM = re.compile(r"([A-Z]+)([A-Z][a-z])")
_SPLIT = re.compile(r"[^0-9A-Za-z\u3040-\u30ff\u3400-\u9fff]+")


def norm(text: object) -> str:
    """归一化：NFKC（全角半角算一样）+ 去空白和标点 + 转小写。"""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = _NORM_STRIP.sub("", s)
    return s.casefold()


def tokens(text: object) -> set[str]:
    """把频道名拆成词（camelCase 和分隔符都算边界）。"""
    s = str(text or "")
    s = _ACRONYM.sub(r"\1 \2", s)
    s = _CAMEL.sub(r"\1 \2", s)
    out: set[str] = set()
    for part in _SPLIT.split(s):
        part = part.strip().lower()
        if part:
            out.add(part)
    return out


def _extra_sets(extra: object) -> tuple[set[str], set[str], set[str]]:
    """把用户配置的附加名单拆成 (ID, handle, 归一化名) 三组。"""
    ids: set[str] = set()
    handles: set[str] = set()
    names: set[str] = set()
    if not extra:
        return ids, handles, names
    if isinstance(extra, str):
        items = [extra]
    elif isinstance(extra, (list, tuple, set)):
        items = list(extra)
    else:
        items = []
    for raw in items:
        s = str(raw or "").strip()
        if not s:
            continue
        if s.startswith("UC") and len(s) >= 20:
            ids.add(s)
            continue
        if s.startswith("@"):
            handles.add(s.casefold())
            continue
        n = norm(s)
        if n:
            names.add(n)
    return ids, handles, names


def match_channel(
    channel_name: object = "",
    channel_id: object = "",
    uploader_id: object = "",
    extra: object = None,
) -> str | None:
    """这个频道是不是官方号？命中返回一句中文原因，没命中返回 None。

    `extra` 是用户配置的附加名单（ID / @handle / 频道名混合）。
    """
    cid = str(channel_id or "").strip()
    if cid and (cid in OFFICIAL_IDS or cid in _extra_sets(extra)[0]):
        return f"官方频道（频道 ID {cid}）"

    handle = str(uploader_id or "").strip()
    if handle.startswith("@") and handle.casefold() in (
        OFFICIAL_HANDLES | _extra_sets(extra)[1]
    ):
        return f"官方频道（{handle}）"

    name = str(channel_name or "").strip()
    if not name:
        return None
    n = norm(name)
    if n and n in (OFFICIAL_NAMES | _extra_sets(extra)[2]):
        return f"官方频道（{name}）"

    # 第 2 层：品牌 + 官方标志
    toks = tokens(name)
    if toks & BRANDS and toks & MARKERS:
        return f"官方频道（{name}）"

    return None


def match_title(title: object) -> str | None:
    """标题本身是不是官方物料？命中返回原因。"""
    t = str(title or "")
    if not t.strip():
        return None
    # 二次创作（解析 / 解说 / reaction）不是官方片源，放行
    if _RE_SECONDARY.search(t):
        return None
    if _RE_OFFICIAL.search(t):
        return "官方物料（标题带「官方 + 预告/PV」）"
    if _RE_STANDALONE.search(t):
        return "官方物料（标题是官方预告片/节目）"
    if _RE_PV.search(t):
        return "官方物料（标题带 PV）"
    low = t.casefold()
    if any(b in low for b in _TITLE_BRANDS) and _RE_MATERIAL.search(t):
        return "官方物料（标题是品牌官方预告）"
    return None


def is_official(
    channel_name: object = "",
    channel_id: object = "",
    uploader_id: object = "",
    title: object = "",
    extra: object = None,
) -> str | None:
    """频道 + 标题一起判，返回第一条命中的原因。"""
    return (
        match_channel(channel_name, channel_id, uploader_id, extra)
        or match_title(title)
    )
