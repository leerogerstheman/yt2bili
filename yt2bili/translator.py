"""翻译层：英文 → 简体中文。

两条链路：
  * local —— MarianMT (Helsinki-NLP/opus-mt-en-zh)，纯本地、零配置、免费
  * llm   —— 大模型翻译并顺带润色，质量更好，但需要 API Key

关键事实：Whisper 自带的 task=translate 只能译成英文，产不出中文，
所以英文音频要变中文必须外挂翻译模型。
"""
from __future__ import annotations

import json
import os
import re
import time

from .llm import _parse_json_array
from .log import get

# 假名（平假名 + 片假名）：用它判「这是日文」，好选 ja-zh 模型
_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")

log = get()

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")


class LocalTranslator:
    """MarianMT 本地翻译（按语言自选模型：日文走 ja-zh，其余走 en-zh）。

    2026-11-18：LLM 额度断供 11 天，而内容一半来自日文频道 ——
    拿 en→zh 模型硬翻日文只会吐出乱码（实测「来来来来来…」）。
    所以加一个日→中模型，带假名的文本自动走它。
    """

    DEFAULT_JA_MODEL = ""   # 默认关闭，见下面注释

    def __init__(self, model: str = "Helsinki-NLP/opus-mt-en-zh", device: str = "cuda",
                 ja_model: str | None = None):
        self.model_id = model
        # 2026-11-18 实测结论：本地模型干不了日文。
        #   · Helsinki 没发布 opus-mt-ja-zh（镜像上 401）；
        #   · 两跳 ja→en→zh 会**瞎翻**：「視力検査で見えすぎる女」→「我看不见,我看不见」、
        #     「時間問題」→「这不仅仅是时间问题,只是时间问题」——错译比乱码更危险。
        # 所以日文标题一律**保留原文**（metainfo 里直接跳过本地翻译），
        # 这里留个开关给以后试验：传 ja_model="Helsinki-NLP/opus-mt-ja-en" 才启用两跳。
        self.ja_model_id = self.DEFAULT_JA_MODEL if ja_model is None else ja_model
        self.device = device
        self._engines: dict[str, tuple] = {}   # model_id -> (tok, model)

    def _ensure(self, model_id: str) -> tuple:
        cached = self._engines.get(model_id)
        if cached is not None:
            return cached
        import torch
        from transformers import MarianMTModel, MarianTokenizer

        log.info("加载本地翻译模型 %s (%s)…", model_id, self.device)
        tok = MarianTokenizer.from_pretrained(model_id)
        mdl = MarianMTModel.from_pretrained(model_id)
        if self.device == "cuda":
            mdl = mdl.to("cuda")
        mdl.eval()
        self._engines[model_id] = (tok, mdl)
        return tok, mdl

    def _model_for(self, chunk: list[str]) -> str:
        """带假名 → 日→中；否则用默认（英→中）。"""
        if self.ja_model_id and any(_KANA_RE.search(t or "") for t in chunk):
            return self.ja_model_id
        return self.model_id

    def translate(self, texts: list[str], batch_size: int = 16, on_progress=None) -> list[str]:
        if not texts:
            return []
        out: list[str] = []
        for i in range(0, len(texts), batch_size):
            chunk = [t if t.strip() else " " for t in texts[i:i + batch_size]]
            ja = bool(self.ja_model_id) and any(_KANA_RE.search(t or "") for t in chunk)
            if ja:
                try:
                    mid = self._run(self.ja_model_id, chunk)      # ja -> en
                    zh = self._run(self.model_id, mid)            # en -> zh
                except Exception as e:  # noqa: BLE001
                    log.warning("日文两跳翻译失败（%s），退回 en→zh", e)
                    zh = self._run(self.model_id, chunk)
            else:
                zh = self._run(self.model_id, chunk)
            out.extend(zh)
            log.info("  本地翻译 %d/%d (%s)", min(i + batch_size, len(texts)), len(texts),
                     "ja→en→zh" if ja else "en-zh")
            if on_progress:
                try:
                    on_progress(min(i + batch_size, len(texts)), len(texts))
                except Exception:  # noqa: BLE001
                    pass
        return out

    def _run(self, model_id: str, chunk: list[str]) -> list[str]:
        tok, mdl = self._ensure(model_id)
        import torch

        batch = tok(chunk, return_tensors="pt", padding=True, truncation=True, max_length=512)
        if self.device == "cuda":
            batch = {k: v.to("cuda") for k, v in batch.items()}
        with torch.no_grad():
            gen = mdl.generate(**batch, max_new_tokens=512, num_beams=4)
        return [z.strip() for z in tok.batch_decode(gen, skip_special_tokens=True)]


class LLMTranslator:
    """大模型英译中 + 润色。"""

    SYSTEM_PROMPT = (
        "你是一名专业的字幕译者，负责把英文字幕翻译成自然、地道的简体中文。\n"
        "硬性要求：\n"
        "1. 输出的 JSON 数组长度必须和输入条数**完全一致**，一条不多一条不少，"
        "顺序严格对应。\n"
        "2. 每条字幕独立成行，不要合并或拆分条目。\n"
        "3. 只输出 JSON 数组本身，不要任何解释、前后缀或代码块标记。\n"
        "4. 专有名词、品牌、型号、兵种名、书名号内的作品名**保留原文**"
        "（如 Warhammer 40K、Blood Angels、Games Workshop、Auspex Tactics），"
        "不要音译、不要意译。\n"
        "5. 数字、单位、价格、百分比、型号编号原样保留。\n"
        "6. 口语用简洁自然的中文表达；单条一般不超过 30 个汉字。\n"
        "7. 如果原文有口音或语法错误，按合理语义翻译即可。"
    )

    def __init__(self, llm, batch_lines: int = 25, fallback=None):
        self.llm = llm
        self.batch_lines = max(1, batch_lines)
        # 本地 MarianMT 兜底：LLM 额度耗尽（429）/网络不通时，字幕仍然是中文。
        # 没有它的话，mode=translate 这条链路一旦 LLM 挂掉，**整条字幕就是英文原文**。
        self.fallback = fallback
        # 熔断：连续这么多批失败就彻底不再调 LLM（省请求、也省时间）
        self._fail_streak = 0
        self._max_fail_streak = 3
        self._retry_at = 0.0

    def translate(self, texts: list[str], on_progress=None) -> list[str]:
        if not texts:
            return []
        out: list[str] = []
        i = 0
        total = len(texts)
        while i < total:
            chunk = texts[i:i + self.batch_lines]
            out.extend(self._translate_chunk(chunk))
            i += len(chunk)
            log.info("  LLM 翻译 %d/%d", min(i, total), total)
            if on_progress:
                try:
                    on_progress(min(i, total), total)
                except Exception:  # noqa: BLE001
                    pass
        return out

    def _local_fallback(self, chunk: list[str]) -> list[str]:
        """LLM 不可用时用本地 MarianMT 翻译这一批。"""
        if self.fallback is None:
            log.warning("LLM 不可用且没有本地翻译兜底，保留英文原文（%d 条）", len(chunk))
            return list(chunk)
        log.warning("LLM 翻译不可用（%d 条），改用本地 MarianMT", len(chunk))
        try:
            return self.fallback.translate(chunk)
        except Exception as e:  # noqa: BLE001
            log.warning("本地翻译也失败了，保留英文原文: %s", e)
            return list(chunk)

    def _translate_chunk(self, chunk: list[str]) -> list[str]:
        """翻译一批；这批出问题就把它二分再试。

        ⚠ 两种失败要分开处理（2026-10-26 踩过）：
          · **压根没响应**（额度耗尽 429 / 网络不通 / 鉴权失败）
            → 整批交给本地 MarianMT，**不要拆半**。
              拆半只会把 1 次失败放大成 15 次失败，每次还带 3 次重试 +
              10/20 秒退避 —— 一条视频白等好几分钟，token 没省下、时间全没了。
          · **有响应但格式不对**（条数对不上 / JSON 解析不了）
            → 拆半重试是合理的，缩小批量重来。
        """
        if not chunk:
            return []
        # 熔断中：直接本地翻译，别再发请求
        if self._fail_streak >= self._max_fail_streak:
            if time.time() >= self._retry_at:
                # 冷却够了，给 LLM 一次机会（额度可能恢复了）
                self._fail_streak = 0
                log.info("冷却结束，再试一次 LLM")
            else:
                return self._local_fallback(chunk)

        payload = json.dumps(chunk, ensure_ascii=False, indent=2)
        content = self.llm._chat(
            [
                {"role": "system", "content": self.SYSTEM_PROMPT},
                {"role": "user", "content": f"请翻译以下 {len(chunk)} 条英文字幕：\n{payload}"},
            ]
        )
        if content is None:
            # 压根没拿到响应 → 整批本地兜底，不拆半
            self._fail_streak += 1
            if self._fail_streak >= self._max_fail_streak:
                # 熔断：接下来 30 分钟都走本地，省掉无谓的请求
                self._retry_at = time.time() + 1800
                log.error("LLM 连续失败 %d 次，接下来 30 分钟不再调用 LLM（直接用本地翻译）",
                          self._fail_streak)
            return self._local_fallback(chunk)

        self._fail_streak = 0
        parsed = _parse_json_array(content)
        if parsed is not None and len(parsed) == len(chunk):
            return [str(x).strip() or c for x, c in zip(parsed, chunk)]

        if len(chunk) == 1:
            log.warning("这一条翻译失败，保留原文: %s", chunk[0][:50])
            return [chunk[0]]

        mid = len(chunk) // 2
        log.warning("批次翻译异常（%d 条），拆成两半重试", len(chunk))
        return (self._translate_chunk(chunk[:mid])
                + self._translate_chunk(chunk[mid:]))


def build_translator(cfg) -> tuple[object, str]:
    """按配置选翻译链路，返回 (translator, 链路名)。"""
    from .llm import LLMRefiner

    llm = LLMRefiner.from_config(cfg)
    if llm:
        log.info("翻译链路：LLM (%s)", llm.model)
        # 本地 MarianMT 留作兜底：LLM 额度耗尽（429）时字幕仍然是中文。
        # LocalTranslator 是懒加载的，构造它不占显存/内存。
        fallback = LocalTranslator(
            model=cfg.get("localize.local_model", "Helsinki-NLP/opus-mt-en-zh"),
            device=cfg.get("localize.device", "cuda"),
        )
        return LLMTranslator(llm, llm.batch_lines, fallback=fallback), "llm"

    lt = LocalTranslator(
        model=cfg.get("localize.local_model", "Helsinki-NLP/opus-mt-en-zh"),
        device=cfg.get("localize.device", "cuda"),
    )
    log.info("翻译链路：本地 MarianMT（未配置 LLM Key）")
    return lt, "local"
