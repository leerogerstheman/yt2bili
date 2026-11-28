"""标题汉化 + 智能简介。

投稿元数据里最容易露怯的两块 —— 标题和简介 —— 这里一并处理：

* **标题汉化**：把英文标题改写成自然的中文标题。有 LLM 时用 LLM
  （能保留专有名词、符合中文标题习惯）；没有 LLM 时退回本地 MarianMT
  直译（标题是短句，直译效果尚可）。
* **智能简介**：拿**已经翻好的中文字幕**当素材，让 LLM 写一段中文简介：
  一句话概括 + 几个要点。没有 LLM 就退回原来的简介模板。

两条链路都失败时不会影响主流程：标题保留原文，简介留空。
"""
from __future__ import annotations

import json
import re
from typing import Any

from .llm import _parse_json_array, _parse_json_object
from .log import get

log = get()

TITLE_PROMPT = (
    "你是一名视频标题汉化编辑，负责把英文 YouTube 视频标题改写成自然的中文标题。\n"
    "硬性要求：\n"
    "1. 只输出一个 JSON 对象：{\"title\": \"中文标题\"}，不要任何解释或代码块标记。\n"
    "2. 中文标题要简洁有力，像中文视频站点的标题，不要生硬的直译腔。\n"
    "3. 长度控制在 30 个汉字以内，太长就提炼要点。\n"
    "4. 品牌、型号、机构、产品名保留原文（如 NVIDIA、RTX 4090、OpenAI、Warhammer）。\n"
    "5. 数字、年份、价格、百分比原样保留。\n"
    "6. 不要夸大、不要添加原文没有的信息，保持原意。\n"
    "7. 如果原标题已经是中文，原样返回。"
)

DESC_PROMPT = (
    "你是一名视频简介编辑。根据给定的字幕内容，为这期视频写一段中文简介。\n"
    "硬性要求：\n"
    "1. 只输出一个 JSON 对象：{\"description\": \"简介正文\"}，不要任何解释或代码块标记。\n"
    "2. 简介结构固定：\n"
    "   第一行：一句话概括这期视频讲了什么（40 字以内）。\n"
    "   空一行。\n"
    "   然后 3~5 条要点，每条一行，以「- 」开头。\n"
    "3. 只依据字幕内容概括，不要编造字幕里没有的信息、数字或结论。\n"
    "4. 品牌、型号、机构、产品名保留原文。\n"
    "5. 语言自然简洁，不要用「本视频」「本期节目」这类套话开头。\n"
    "6. 总长度控制在 500 字以内。"
)

TAG_PROMPT = (
    "你是一名 B 站视频标签编辑。根据视频信息，为这期视频推荐中文标签。\n"
    "硬性要求：\n"
    "1. 只输出 JSON 数组：[\"标签1\", \"标签2\"]，不要任何解释或代码块标记。\n"
    "2. 标签必须具体、有检索价值。优先从这些维度里挑：\n"
    "   · 作品名 / 游戏名（英文作品名用通行中文译名，如 Hearthstone 写成「炉石传说」）\n"
    "   · 版本 / 资料片 / 赛季 / 更新代号\n"
    "   · 职业、流派、卡组、阵容、型号\n"
    "   · 角色名、卡牌名、人物、机构、品牌\n"
    "   · 玩法类型（攻略、实况、开箱、对战…）\n"
    "   · 作者 / 主播名\n"
    "3. 不要「游戏」「娱乐」「热门」「视频」这种到处都有的空标签。\n"
    "4. 一个标签里不要中英混杂（不要「电视 commercials」「乌戈洛 travell」这种）。\n"
    "   要翻译就整个翻译，要保留就整个保留。\n"
    "5. 不要出现互相包含的重复标签：给了「炉石传说」就不要再给「炉石传说动画」；\n"
    "   给了「卡牌对战」就不要再给「对战实况」。\n"
    "6. 同一个作品不要同时给中文译名和英文原名（要「炉石传说」就不要「Hearthstone」）。\n"
    "7. 每个标签 2~12 个字，不要有空格、逗号、标点和换行。\n"
    "8. 数量必须正好等于要求的个数，不要多也不要少。\n"
    "9. 标签之间不要重复。\n"
    "示例：\n"
    "  好：[\"炉石传说\", \"冰封王座\", \"死亡骑士\", \"天梯上分\", \"卡牌对战\"]\n"
    "  坏：[\"Hearthstone\", \"游戏\", \"娱乐\", \"炉石传说动画\", \"电视 commercials\"]"
)

MORE_TAG_PROMPT = (
    "你是一名 B 站视频标签编辑。已经有一些标签了，现在需要**补充**新的。\n"
    "硬性要求：\n"
    "1. 只输出 JSON 数组：[\"标签1\", \"标签2\"]，不要任何解释或代码块标记。\n"
    "2. 新标签不能和已有的重复，也不能是已有标签的子串或超集"
    "（已有「炉石传说」就别再给「炉石传说动画」）。\n"
    "3. 继续按「作品名 / 版本 / 职业流派 / 角色卡牌 / 玩法类型 / 主播名」这些维度找。\n"
    "4. 每个标签 2~12 个字，不要有空格、逗号、标点和换行。\n"
    "5. 数量必须正好等于要求的个数。"
)


def drop_contained(tags: list[str]) -> list[str]:
    """丢掉被别的标签包含的标签。

    模型有时会同时给「炉石传说」和「炉石传说动画」，
    留一个更通用的就行（长的那个基本搜不到）。
    """
    out = []
    for t in tags:
        if any(o != t and o in t for o in tags):
            continue
        out.append(t)
    return out


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def _bad_translation(zh: str) -> str | None:
    """译文像不像垃圾。像就返回原因，否则 None。

    2026-11-18 加：openapi zen 月度额度用完后，标题全落到本地 MarianMT，
    实测吐出这些鬼东西直接投上了 B 站：
        「来来来来来,来来来来来,…」
        「这改变了一切! ~~~~~~~~~~~~…」
        「伊多隆 ? ? ? ? ? ?」
        「7.2 Bng Ths19.n DPS DPS c Buff C c c Mhunnh 和 m Mhuu」
    宁可标题保留原文，也别发这种。判据都是高置信度的，不误伤正常中文标题。
    """
    s = (zh or "").strip()
    if not s:
        return "空"
    n = len(s)
    if s.count("?") + s.count("？") >= 3 and (s.count("?") + s.count("？")) / n > 0.25:
        return "问号过多"
    if re.search(r"[~～]{3,}|[!！]{4,}|[?？]{3,}|[-—_]{5,}", s):
        return "标点堆砌"
    # 单字符重复占比过高（「来来来来来」那种）
    from collections import Counter

    ch, cnt = Counter(s).most_common(1)[0]
    if n >= 8 and cnt / n >= 0.4:
        return f"单字重复（'{ch}' {cnt}/{n}）"
    if n >= 10 and len(set(s)) <= max(3, n // 5):
        return "字符种类太少"
    # 中文占比过低 = 没翻成中文（越南语/英文字母堆砌）
    cjk = sum(1 for c in s if "\u4e00" <= c <= "\u9fff")
    if n >= 8 and cjk / n < 0.2:
        return f"中文占比过低（{cjk}/{n}）"
    return None


# 假名（平假名 + 片假名）。日文标题里汉字多，光看汉字会把它当成中文，
# 于是整条标题不翻译 —— 2026-11-02 实测：那批高达/明日方舟的日文标题
# 全部原样搬了过去（「疑惑の新作HGガンダム…」），用户一眼就看出来了。
_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")


def _is_chinese_title(text: str) -> bool:
    """这条标题是不是**中文**（含汉字且不含假名）。

    日文标题哪怕一半是汉字，只要有一个假名就当外文处理。
    纯汉字又无法判断的（比如中日同形）按中文处理，宁可不动。
    """
    if not _has_cjk(text):
        return False
    return not bool(_KANA_RE.search(text or ""))


def sanitize_tags(tags: list[str], limit: int = 10, max_len: int = 20) -> list[str]:
    """清洗标签：B 站要求短、干净、不重复。

    截断到词边界 —— 直接砍会把 "Tolarian Community College" 砍成
    "TolarianCommunityCol" 这种半截词。
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        if raw is None:
            continue
        # 逗号、顿号、分号、斜杠这类会破坏 B 站逗号分隔的字符直接删掉；
        # 空格保留（拉丁文里那是词分隔符）
        t = re.sub(r"[,，、;；#|/\\]+", "", str(raw))
        t = re.sub(r"\s+", " ", t).strip()
        t = t.strip("「」『』\"'“”‘’()（）[]【】")
        if not t:
            continue
        if len(t) > max_len:
            cut = t[:max_len]
            if " " in cut:
                cut = cut.rsplit(" ", 1)[0]
            t = cut.strip()
        if not t:
            continue
        key = t.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
        if len(out) >= max(1, limit):
            break
    return out


class MetadataLocalizer:
    """标题汉化 + 智能简介。"""

    def __init__(
        self,
        llm: Any = None,
        *,
        enabled: bool = True,
        do_title: bool = True,
        do_desc: bool = True,
        do_tags: bool = True,
        tag_count: int = 8,
        max_desc_chars: int = 500,
        local_fallback: bool = True,
    ):
        self.llm = llm
        self.enabled = enabled
        self.do_title = do_title
        self.do_desc = do_desc
        self.do_tags = do_tags
        self.tag_count = max(1, int(tag_count))
        self.max_desc_chars = max(80, int(max_desc_chars))
        self.local_fallback = local_fallback
        self._local = None      # MarianMT（懒加载）
        self._local_failed = False

    @classmethod
    def from_config(cls, cfg, llm: Any = None) -> "MetadataLocalizer":
        from .llm import LLMRefiner

        sec = cfg.get("metadata", {}) or {}
        if llm is None:
            llm = LLMRefiner.from_config(cfg)
        return cls(
            llm,
            enabled=bool(sec.get("enabled", True)),
            do_title=bool(sec.get("title", True)),
            do_desc=bool(sec.get("description", True)),
            do_tags=bool(sec.get("tags", True)),
            tag_count=int(sec.get("tag_count", 8) or 8),
            max_desc_chars=int(sec.get("max_desc_chars", 500) or 500),
            local_fallback=bool(sec.get("local_fallback", True)),
        )

    @property
    def active(self) -> bool:
        return self.enabled and (self.do_title or self.do_desc or self.do_tags)

    # ── 标题 ──────────────────────────────────────────────────────
    def localize_title(self, title: str, local_translator: Any = None) -> str:
        """返回中文标题；拿不到就返回空串（调用方保留原文）。"""
        if not self.active or not self.do_title:
            return ""
        title = (title or "").strip()
        if not title:
            return ""
        if _is_chinese_title(title):
            return title        # 本来就是中文（日文有假名，不算）

        if self.llm:
            out = self._llm_title(title)
            if out and not _bad_translation(out):
                return out

        if self.local_fallback:
            out = self._local_title(title, local_translator)
            if out:
                why = _bad_translation(out)
                if why:
                    # 2026-11-18：LLM 额度用完后本地模型顶上，开始吐
                    # 「来来来来来…」「伊多隆 ? ? ? ? ? ?」这种垃圾。
                    # 宁可标题保留原文，也不要这种。
                    log.warning("本地译文像垃圾（%s），标题保留原文: %s", why, out[:40])
                    return ""
                return out
        return ""

    def _llm_title(self, title: str) -> str:
        content = self.llm._chat(
            [
                {"role": "system", "content": TITLE_PROMPT},
                {"role": "user", "content": f"原标题：{title}"},
            ]
        )
        data = _parse_json_object(content) if content else None
        if not data:
            log.warning("LLM 没给出可用的中文标题，保留原文")
            return ""
        out = str(data.get("title") or "").strip()
        # 模型偶尔会把解释写进 title 里，太长就当没成功
        if len(out) > 80:
            log.warning("LLM 返回的标题过长（%d 字），忽略", len(out))
            return ""
        return out

    def _local_title(self, title: str, local_translator: Any = None) -> str:
        """本地 MarianMT 直译标题（没有 LLM 时的兜底）。"""
        # 2026-11-18：本地模型翻不了日文（Helsinki 无 ja-zh；两跳 ja→en→zh 会瞎翻）。
        # 与其发个错译，不如保留日文原文。
        if re.search(r"[\u3040-\u309f\u30a0-\u30ff]", title or ""):
            log.info("日文标题本地模型翻不了，保留原文: %s", (title or "")[:36])
            return ""
        translator = local_translator
        if translator is None:
            if self._local_failed:
                return ""
            try:
                from .translator import LocalTranslator

                translator = LocalTranslator()
                self._local = translator
            except Exception as e:  # noqa: BLE001
                log.warning("本地翻译模型加载失败，标题保留原文: %s", e)
                self._local_failed = True
                return ""
        try:
            out = translator.translate([title])
        except Exception as e:  # noqa: BLE001
            log.warning("本地标题翻译失败: %s", e)
            return ""
        if not out or not out[0]:
            return ""
        zh = out[0].strip()
        # Marian 偶尔会吐出英文原文，等于没翻译
        if not _has_cjk(zh):
            return ""
        return zh

    # ── 标签 ──────────────────────────────────────────────────────
    def generate_tags(
        self,
        title: str,
        channel: str = "",
        subtitle_text: str = "",
        original_desc: str = "",
        count: int | None = None,
    ) -> list[str]:
        """根据视频内容推荐中文标签。

        素材优先级：中文标题 > 字幕 > 频道名 > 原简介。
        没有 LLM 就返回空列表（调用方退回固定标签）。
        """
        if not self.active or not self.do_tags or not self.llm:
            return []
        n = max(1, int(count or self.tag_count))

        facts = [f"中文标题：{title or ''}"]
        if channel:
            facts.append(f"频道：{channel}")
        if original_desc:
            facts.append(f"原简介：{original_desc[:400]}")
        user = "\n".join(facts)
        if subtitle_text:
            user += "\n\n字幕节选：\n" + subtitle_text

        content = self.llm._chat(
            [
                {"role": "system", "content": TAG_PROMPT},
                {"role": "user", "content": f"请推荐 {n} 个标签。\n{user}"},
            ]
        )
        parsed = _parse_json_array(content) if content else None
        if not parsed:
            log.warning("LLM 没给出可用的标签")
            return []
        tags = drop_contained(sanitize_tags([str(x) for x in parsed], limit=n))

        # 数量不够就再要一轮（明确告诉模型已经有哪些，避免重复）
        if len(tags) < n:
            extra = self._ask_more_tags(
                title, channel, subtitle_text, original_desc, tags, n - len(tags),
            )
            if extra:
                tags = sanitize_tags(tags + extra, limit=n)

        if len(tags) < n:
            log.info("标签只凑到 %d 个（要 %d 个）", len(tags), n)
        return tags

    def _ask_more_tags(
        self,
        title: str,
        channel: str,
        subtitle_text: str,
        original_desc: str,
        existing: list[str],
        need: int,
    ) -> list[str]:
        """补一轮标签。"""
        if need <= 0 or not self.llm:
            return []
        facts = [f"中文标题：{title or ''}"]
        if channel:
            facts.append(f"频道：{channel}")
        if original_desc:
            facts.append(f"原简介：{original_desc[:400]}")
        user = "\n".join(facts)
        if subtitle_text:
            user += "\n\n字幕节选：\n" + subtitle_text
        user += "\n\n已经有的标签：" + "、".join(existing)

        content = self.llm._chat(
            [
                {"role": "system", "content": MORE_TAG_PROMPT},
                {"role": "user", "content": f"请再补 {need} 个新标签。\n{user}"},
            ]
        )
        parsed = _parse_json_array(content) if content else None
        if not parsed:
            return []
        # 去掉和已有标签「互相包含」的
        out = []
        for raw in parsed:
            t = str(raw).strip()
            if not t:
                continue
            if any(t in e or e in t for e in existing):
                continue
            out.append(t)
        return out

    # ── 简介 ──────────────────────────────────────────────────────
    def generate_description(
        self,
        title: str,
        subtitle_text: str = "",
        original_desc: str = "",
        channel: str = "",
        duration: int = 0,
    ) -> str:
        """生成中文简介；没有 LLM 或失败就返回空串。"""
        if not self.active or not self.do_desc or not self.llm:
            return ""
        subtitle_text = (subtitle_text or "").strip()
        # 2026-11-08：字幕链路停用后没有字幕素材了（B 站用自己的 AI 字幕），
        # 简介改成用「标题 + 频道 + 原简介」当素材；两样都没有才跳过。
        if not subtitle_text and not (original_desc or "").strip():
            log.info("没有字幕也没有原简介，跳过智能简介")
            return ""

        facts = [f"原标题：{title or ''}"]
        if channel:
            facts.append(f"频道：{channel}")
        if duration:
            facts.append(f"时长：{int(duration)} 秒")
        if original_desc:
            facts.append(f"原简介（供参考，可信度低于字幕）：{original_desc[:600]}")

        user = "\n".join(facts)
        if subtitle_text:
            user += "\n\n字幕内容（可能是节选，抽样自完整字幕）：\n" + subtitle_text
        else:
            user += ("\n\n（本片没有字幕素材，请只根据上面的标题/频道/原简介写简介，"
                     "不要编造括号里没提到的剧情细节。）")
        content = self.llm._chat(
            [
                {"role": "system", "content": DESC_PROMPT},
                {"role": "user", "content": user},
            ]
        )
        data = _parse_json_object(content) if content else None
        if not data:
            log.warning("LLM 没给出可用的简介，退回模板")
            return ""
        desc = str(data.get("description") or "").strip()
        if not desc:
            return ""
        if len(desc) > self.max_desc_chars:
            desc = desc[: self.max_desc_chars].rstrip() + "…"
        return desc


def sample_subtitles(lines: list[str], limit: int = 150) -> str:
    """从字幕里抽样，保证覆盖整段视频。

    全量塞给模型又慢又贵，而且开头结尾权重过高；
    这里均匀抽样，想看全貌又控制得住长度。
    """
    lines = [l for l in (lines or []) if l and l.strip()]
    if not lines:
        return ""
    if len(lines) <= limit:
        return "\n".join(lines)

    # 均匀取 limit 条，保证第一条和最后一条都在
    step = (len(lines) - 1) / (limit - 1)
    picked = [lines[int(round(i * step))] for i in range(limit)]
    out = []
    for i, text in enumerate(picked):
        out.append(text)
    return "\n".join(out)


def subtitles_to_text(subtitle_json: Any) -> str:
    """从 B 站格式的字幕 JSON 里取出纯文本。"""
    if isinstance(subtitle_json, str):
        try:
            subtitle_json = json.loads(subtitle_json)
        except Exception:  # noqa: BLE001
            return ""
    if not isinstance(subtitle_json, dict):
        return ""
    body = subtitle_json.get("body") or []
    out = []
    for item in body:
        if isinstance(item, dict):
            text = str(item.get("content") or "").strip()
            if text:
                out.append(text)
    return "\n".join(out)
