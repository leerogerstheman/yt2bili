"""内容规避规则：按「创作者」和「特别话题」自动跳过视频。

两类规则：

* **创作者黑名单** —— 频道 ID（UC...）、@handle，或频道名关键字。
  命中就把这个创作者的所有视频挡在外面。
* **特别话题黑名单** —— 标题关键字、简介关键字，或正则。
  命中就跳过这条视频（广告、恰饭、某个不想碰的话题……）。

规则在两个地方生效：

* **发现阶段**（最省）—— 命中的视频根本不进队列，连标题都不入库。
* **处理阶段**（兜底）—— 队列里早就躺着的、手动 `process-url` 的，
  在下视频之前再拦一道。

匹配统一做归一化：全角转半角（NFKC）、去零宽字符、折叠空白、忽略大小写。
中文不受大小写影响，但「ＡＩ 工具」这种全角写法能正常命中「AI 工具」。
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

from .log import get

log = get()

# 频道 ID：UC 开头共 24 位
_CHANNEL_ID_RE = re.compile(r"^uc[0-9a-z_-]{22}$")

# 测试服 / BETA 类关键词（正则，忽略大小写）。
# 2026-11-17 起默认启用：这类内容被版权方（尤其米哈游）主动清理，
# 实测 5 天内 4 条被删全是它。要放宽就在 config 的
# filters.test_server_keywords 里写自己的列表（写了就不再用这份默认值）。
DEFAULT_TEST_SERVER_KEYWORDS = [
    r"测试服|測試服",           # 中文
    r"内测|內測|封测|封測",
    r"(?<![a-z])beta(?![a-z])",  # 英文 beta（避免 alphabet 之类误伤）
    r"ベータ|β版|シータ版",      # 日文
    r"テストサーバー|テストプレイ|テスト版|先行プレイ",  # 日文的「测试服/先行试玩」
]

# 标题里去掉的「非文字」字符（空白、标点、emoji 全算）
_TITLE_JUNK_RE = re.compile(r"[\W_]+", re.UNICODE)


def check_title_quality(title: str) -> str | None:
    """标题本身是不是废稿（2026-11-01 加）。

    实测抓到过标题 `1 1 1 1 1 1 1 1 …`（上传者乱打的）一路走到投稿。
    判据只两条，都很保守，不会误伤正常标题：

    * 去掉空白/标点/emoji 后有效字符 < 4 个
    * 单个字符占有效字符 60% 以上（重复堆砌）

    返回原因（中文）或 None。
    """
    core = _TITLE_JUNK_RE.sub("", title or "")
    n = len(core)
    if n < 4:
        return f"标题有效字符太少（{n} 个）：{(title or '')[:30]}"
    from collections import Counter

    ch, cnt = Counter(core).most_common(1)[0]
    if cnt / n >= 0.6:
        return f"标题是重复字符堆砌（'{ch}' 占 {cnt}/{n}）：{(title or '')[:30]}"
    return None


def _norm(value: Any) -> str:
    """归一化文本：NFKC + 去零宽 + 折叠空白 + casefold。"""
    if value is None:
        return ""
    s = unicodedata.normalize("NFKC", str(value))
    s = s.replace("\u200b", "").replace("\ufeff", "").replace("\u00a0", " ")
    s = re.sub(r"\s+", " ", s)
    return s.strip().casefold()


def _as_list(value: Any) -> list[str]:
    """配置里可能写成字符串、字符串列表，或者逗号分隔的字符串。"""
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,，\n;；]+", value)
        return [p.strip() for p in parts if p.strip()]
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            if item is None:
                continue
            out.extend(_as_list(item))
        return out
    return [str(value).strip()]


class ContentFilter:
    """内容规避规则。"""

    def __init__(self, cfg: Any = None):
        self.channel_ids: set[str] = set()     # 归一化后的频道 ID / handle
        self.channel_names: list[str] = []     # 频道名关键字
        self.creators: list[str] = []          # 创作者名关键字
        self.topics: list[str] = []            # 标题关键字
        self.descriptions: list[str] = []      # 简介关键字
        self.patterns: list[re.Pattern] = []   # 正则
        self.pattern_sources: list[str] = []   # 正则原文（报错时回显）
        # 语言白名单：只搬这些语言（如 ["en","ja"]）。空 = 不限制。
        self.languages: list[str] = []
        # 官方频道排除：总开关 + 用户附加名单（ID / @handle / 频道名）。
        self.block_official: bool = True
        self.official_extra: list[str] = []
        if cfg is not None:
            self.load(cfg)

    # ── 载入 ──────────────────────────────────────────────────────
    @classmethod
    def from_config(cls, cfg: Any) -> "ContentFilter":
        return cls(cfg)

    def load(self, cfg: Any) -> None:
        """从配置对象（Config）或普通 dict 读规则。"""
        sec: Any = {}
        if hasattr(cfg, "section"):
            sec = cfg.section("filters")
        elif isinstance(cfg, dict):
            sec = cfg.get("filters") or {}

        self.channel_ids = set()
        self.channel_names = []
        for raw in _as_list(sec.get("blocked_channels")):
            key = _norm(raw)
            if not key:
                continue
            if _CHANNEL_ID_RE.match(key) or key.startswith("@"):
                self.channel_ids.add(key)
            else:
                # 没写 ID/handle 的，当成频道名关键字
                self.channel_names.append(key)

        self.creators = [_norm(x) for x in _as_list(sec.get("blocked_creators")) if _norm(x)]
        self.topics = [_norm(x) for x in _as_list(sec.get("blocked_topics")) if _norm(x)]
        self.descriptions = [
            _norm(x) for x in _as_list(sec.get("blocked_descriptions")) if _norm(x)
        ]

        self.patterns = []
        self.pattern_sources = []
        for raw in _as_list(sec.get("blocked_patterns")):
            try:
                self.patterns.append(re.compile(raw, re.IGNORECASE))
                self.pattern_sources.append(raw)
            except re.error as e:
                log.warning("规避规则里的正则写错了，已忽略 %r: %s", raw, e)

        # 语言白名单（只搬英文/日文之类的）
        from . import langdetect

        self.languages = langdetect.normalize_langs(
            sec.get("languages") or sec.get("allowed_languages"))

        # 官方频道排除（2026-10-25 加：用户反馈官方内容被投诉锁定）
        # 总开关默认开；official_channels 是用户的**附加**名单，
        # 内置名单在 yt2bili/official.py 里（频道 ID 精确匹配，零误伤）。
        self.block_official = bool(sec.get("block_official_channels", True))
        self.official_extra = [str(x).strip() for x in _as_list(
            sec.get("official_channels")) if str(x).strip()]

        # 测试服 / BETA 内容（2026-11-17 用户选 C 方案后加）
        # 依据：5 天被版权方删 4 条，全是「测试服 / BETA 实机」或「官方动画预告」。
        # 米哈游对测试服泄露查得最紧，这类搬上去基本等于自投罗网。
        # 开关默认开；关键词可覆盖（想要更多/更少直接在 config 里写）。
        self.block_test_server = bool(sec.get("block_test_server", True))
        kws = _as_list(sec.get("test_server_keywords"))
        self.test_keywords = (
            [str(x) for x in kws] if kws else list(DEFAULT_TEST_SERVER_KEYWORDS)
        )
        self._test_res = []
        for kw in self.test_keywords:
            try:
                self._test_res.append((kw, re.compile(kw, re.IGNORECASE)))
            except re.error as e:
                log.warning("测试服关键词不是合法正则，已忽略 %r: %s", kw, e)

    # ── 判定 ──────────────────────────────────────────────────────
    @property
    def active(self) -> bool:
        """有没有生效的规则。没有规则就别浪费开销做判定。"""
        return bool(
            self.channel_ids
            or self.channel_names
            or self.creators
            or self.topics
            or self.descriptions
            or self.patterns
            or self.languages
            or self.block_official
        )

    def check(
        self,
        *,
        title: str = "",
        channel_id: str = "",
        channel_name: str = "",
        uploader_id: str = "",
        description: str = "",
    ) -> str | None:
        """命中就返回原因（中文一句话），没命中返回 None。"""
        if not self.active:
            return None

        # ── 标题质量兜底（2026-11-01）──
        # 实测抓到过标题是「1 1 1 1 1 1 1 1 …」的视频，一路走到投稿，
        # 搬过去就是废稿。只在这个调用**带了标题**时判 ——
        # check() 也会被「只查频道/创作者」的调用方用到（单测就是这种），
        # 没传标题不代表标题有问题。
        if title:
            reason = check_title_quality(title)
            if reason:
                return reason

        cid = _norm(channel_id)
        uid = _norm(uploader_id)
        name = _norm(channel_name)

        # ── 官方频道（最优先：版权投诉主要就是它来的）────────────
        if self.block_official:
            from . import official

            reason = official.match_channel(
                channel_name=channel_name, channel_id=channel_id,
                uploader_id=uploader_id, extra=self.official_extra,
            )
            if reason:
                return reason

        # ── 创作者 ──
        if cid and cid in self.channel_ids:
            return f"创作者黑名单（频道 {channel_id}）"
        if uid and uid in self.channel_ids:
            return f"创作者黑名单（{uploader_id}）"
        if name:
            for kw in self.channel_names:
                if kw in name:
                    return f"频道名黑名单（{channel_name}）"
        creator_text = name or channel_name
        if creator_text:
            for kw in self.creators:
                if kw in _norm(creator_text):
                    return f"创作者黑名单（{creator_text}）"

        # ── 测试服 / BETA（版权方重点清理对象，放在话题黑名单前）──
        if self.block_test_server and title:
            for kw, pat in self._test_res:
                try:
                    if pat.search(title):
                        return f"测试服/BETA 内容（命中「{kw}」，版权风险高）"
                except Exception:  # noqa: BLE001
                    continue

        # ── 特别话题 ──
        t = _norm(title)
        if t:
            for kw in self.topics:
                if kw in t:
                    return f"话题黑名单（标题命中「{kw}」）"
        d = _norm(description)
        if d:
            for kw in self.descriptions:
                if kw in d:
                    return f"话题黑名单（简介命中「{kw}」）"
        if self.patterns:
            haystack = f"{t}\n{d}"
            for pat in self.patterns:
                try:
                    if pat.search(haystack):
                        return f"话题黑名单（正则命中「{pat.pattern}」）"
                except Exception:  # noqa: BLE001
                    continue

        # ── 官方物料（标题层）─────────────────────────────────────
        # 官方频道被挡掉了，但**个人 UP 转载的官方片源**照样会被投诉，
        # 所以标题也判一层：官方预告片 / official trailer / 品牌 + 预告。
        if self.block_official:
            from . import official

            reason = official.match_title(title)
            if reason:
                return reason

        # ── 语言白名单 ──
        # 放最后：前面的黑名单更精确，先命中先报。
        if self.languages:
            from . import langdetect

            reason = langdetect.check_title_lang(title, self.languages)
            if reason:
                return reason
        return None

    def check_language(self, title: str, language: str = "") -> str | None:
        """只判语言（标题 + 音轨语言），不管黑名单。

        单独拆出来是因为「语言」跟「规避规则」性质不同：
        force（手动强过规则）不该把语言白名单也一起强过 ——
        用户设了「只搬英文日文」，手动贴个中文链接进来也不该搬。
        """
        if not self.languages:
            return None
        from . import langdetect

        reason = langdetect.check_title_lang(title, self.languages)
        if reason:
            return reason
        return langdetect.check_meta_lang(language, self.languages)

    def is_blocked(self, **kwargs: Any) -> bool:
        return self.check(**kwargs) is not None

    # ── 展示 ──────────────────────────────────────────────────────
    def describe(self) -> list[str]:
        """人类可读的规则清单，给 CLI / Web 控制台显示。"""
        out: list[str] = []
        if self.channel_ids:
            out.append("频道/Handle 黑名单：" + ", ".join(sorted(self.channel_ids)))
        if self.channel_names:
            out.append("频道名关键字：" + ", ".join(self.channel_names))
        if self.creators:
            out.append("创作者关键字：" + ", ".join(self.creators))
        if self.topics:
            out.append("标题话题关键字：" + ", ".join(self.topics))
        if self.descriptions:
            out.append("简介话题关键字：" + ", ".join(self.descriptions))
        if self.pattern_sources:
            out.append("正则：" + ", ".join(self.pattern_sources))
        if self.block_official:
            from . import official

            extra = f"，附加 {len(self.official_extra)} 条" if self.official_extra else ""
            out.append(
                f"官方频道排除（内置 {len(official.OFFICIAL_IDS)} 个频道 ID"
                f"{extra}）"
            )
        return out

    def summary(self) -> str:
        rows = self.describe()
        return "；".join(rows) if rows else "（没有配置规避规则）"


def is_video_id(value: str) -> bool:
    """判断是不是视频 ID（11 位），用来把搜索结果里的「频道条目」剔掉。

    YouTube 搜索结果里频道和视频混在一起，频道条目的 id 是 24 位 UC...
    当成视频塞进队列，后面下载必然失败。
    """
    v = (value or "").strip()
    return len(v) == 11 and not v.startswith("UC")


def matches_any(text: str, keywords: Iterable[str]) -> str | None:
    """在 text 里找第一个命中的关键字（已归一化）。"""
    t = _norm(text)
    for kw in keywords:
        k = _norm(kw)
        if k and k in t:
            return kw
    return None
