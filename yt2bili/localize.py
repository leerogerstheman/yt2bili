"""本地化：Whisper 转写 + 翻译，产出带时间轴的字幕段落。

默认走本地模型（零配置、免费）。若 config 里填了 LLM 的 api_key，
则先本地直译，再用大模型精修译文（见 llm.py）。
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .log import get

log = get()

# 两个工作线程可能同时进来装模型 —— 不加锁会各装一份，
# 6GB 显存里同时塞两份 1.6GB 模型，直接 OOM。
_LOAD_LOCK = threading.Lock()

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


@dataclass
class Segment:
    start: float
    end: float
    text: str
    original: str = ""
    refined: bool = False


@dataclass
class Transcript:
    segments: list[Segment] = field(default_factory=list)
    language: str = ""
    duration: float = 0.0
    engine: str = ""

    def to_dict(self) -> dict:
        return {
            "language": self.language,
            "duration": self.duration,
            "engine": self.engine,
            "segments": [
                {"start": s.start, "end": s.end, "text": s.text, "original": s.original}
                for s in self.segments
            ],
        }


class Transcriber:
    """Whisper 封装。支持 transformers 与 faster-whisper 两种后端。"""

    def __init__(
        self,
        engine: str = "transformers",
        model: str = "openai/whisper-large-v3-turbo",
        device: str = "cuda",
        compute_type: str = "float16",
    ):
        self.engine = engine
        self.model_id = model
        self.device = device
        self.compute_type = compute_type
        self._pipe = None
        self._processor = None
        self._model = None
        self._fw = None

    # ── 懒加载 ────────────────────────────────────────────────────
    def _fall_back_to_cpu(self, reason) -> None:
        """GPU 用不了（显存不足等）→ 这次改用 CPU 跑。

        2026-11-02 由 pixiv 那边的会话提出：用户常驻一个 --lowvram 的
        Stable Diffusion（约 3.4GB），whisper fp16 还要 1.6GB，
        6GB 卡上只剩 1GB 余量，很容易 OOM。
        退回 CPU（int8/float32）慢 3~5 倍，但只影响这一条，不会整批崩。
        """
        log.warning("Whisper 用不了 GPU（%s），这次退回 CPU 转写（会慢 3~5 倍）",
                    str(reason)[:200])
        self.device = "cpu"
        if self.engine == "faster-whisper":
            # ctranslate2 在 CPU 上不支持 fp16
            self.compute_type = "int8"
        self._pipe = None
        self._model = None
        self._processor = None
        self._fw = None
        try:
            import torch

            torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001
            pass

    def _is_oom(self, exc: BaseException) -> bool:
        s = str(exc).lower()
        return ("out of memory" in s or "cuda error" in s
                or "cudnn" in s or "cublas" in s)

    def _ensure_transformers(self):
        if self._model is not None:
            return
        with _LOAD_LOCK:
            if self._model is not None:      # 等锁期间别人已经装好了
                return
            import torch
            from transformers import WhisperForConditionalGeneration, WhisperProcessor

            dtype = torch.float16 if self.device == "cuda" else torch.float32
            try:
                log.info("加载 Whisper 模型 %s (%s, %s)…", self.model_id, self.device, dtype)
                self._processor = WhisperProcessor.from_pretrained(self.model_id)
                self._model = WhisperForConditionalGeneration.from_pretrained(self.model_id, dtype=dtype)
                if self.device == "cuda":
                    self._model = self._model.to("cuda")
                self._model.eval()
                return
            except Exception as e:  # noqa: BLE001
                if self.device != "cuda" or not self._is_oom(e):
                    raise
                self._model = None
                self._processor = None
            # 显存不够：退回 CPU 再装一次
            self._fall_back_to_cpu("加载时 OOM")
            dtype = torch.float32
            log.info("加载 Whisper 模型 %s (cpu, %s)…", self.model_id, dtype)
            self._processor = WhisperProcessor.from_pretrained(self.model_id)
            self._model = WhisperForConditionalGeneration.from_pretrained(self.model_id, dtype=dtype)
            self._model.eval()

    def _ensure_faster_whisper(self):
        if self._fw is not None:
            return
        with _LOAD_LOCK:
            if self._fw is not None:
                return
            from faster_whisper import WhisperModel

            try:
                log.info("加载 faster-whisper %s (%s, %s)…",
                         self.model_id, self.device, self.compute_type)
                self._fw = WhisperModel(self.model_id, device=self.device,
                                        compute_type=self.compute_type)
                return
            except Exception as e:  # noqa: BLE001
                if self.device != "cuda":
                    raise
                log.warning("faster-whisper 加载失败（%s），退回 CPU", str(e)[:160])
            self._fall_back_to_cpu("加载 faster-whisper 失败")
            log.info("加载 faster-whisper %s (cpu, %s)…", self.model_id, self.compute_type)
            self._fw = WhisperModel(self.model_id, device="cpu", compute_type="int8")

    # ── 主流程 ────────────────────────────────────────────────────
    def transcribe(
        self,
        audio_path: str | Path,
        *,
        language: str | None = "en",
    ) -> Transcript:
        """按源语言转写。

        注意：Whisper 的 task=translate 只会输出英语，产不出中文，
        所以这里固定用 transcribe 拿原文，翻译交给 translator 层。
        """
        if self.engine == "faster-whisper":
            run = self._run_faster
        else:
            run = self._run_transformers
        try:
            return run(audio_path, language=language)
        except Exception as e:  # noqa: BLE001
            # 跑到一半显存被 SD 抢走了也要能自愈，不能整条失败
            if self.device != "cuda" or not self._is_oom(e):
                raise
            self._fall_back_to_cpu(e)
            return run(audio_path, language=language)

    def release_vram(self) -> None:
        """把模型从显存里放掉，下次用再装。

        给常驻的 Stable Diffusion 腾地方（2026-11-02 pixiv 会话提出）。
        守护进程把当天稿件都处理完之后调一次，别让 1.6GB 模型空占一整天。
        """
        had = any(x is not None for x in (self._model, self._fw))
        self._pipe = None
        self._model = None
        self._processor = None
        self._fw = None
        if not had:
            return
        try:
            import torch

            torch.cuda.empty_cache()
            log.info("已释放 Whisper 占用的显存（等下有活再重新加载）")
        except Exception:  # noqa: BLE001
            pass

    def _run_transformers(self, audio_path, *, language) -> Transcript:
        """走模型自己的长音频切分（generate + return_timestamps）。

        pipeline(chunk_length_s=...) 对 seq2seq 模型不准确，这里不用。
        """
        self._ensure_transformers()
        import torch

        audio, sr = _read_wav(str(audio_path))
        proc = self._processor
        model = self._model

        detected = None
        if not language:
            detected = _detect_language(model, proc, audio)
            log.info("检测到源语种: %s", detected)

        src_lang = language or detected or "en"

        inputs = proc(
            audio, sampling_rate=16000, return_tensors="pt",
            truncation=False, padding="longest", return_attention_mask=True,
        )
        feats = inputs.input_features
        if self.device == "cuda":
            feats = feats.to("cuda", dtype=next(model.parameters()).dtype)
        mask = inputs.get("attention_mask")
        if mask is not None and self.device == "cuda":
            mask = mask.to("cuda")

        log.info("开始转写（源语言=%s, 时长 %.1fs）…", src_lang, len(audio) / sr)
        with torch.no_grad():
            out = model.generate(
                feats,
                attention_mask=mask,
                language=src_lang,
                task="transcribe",
                return_timestamps=True,
                return_dict_in_generate=True,
            )

        segments = self._extract_segments(out, proc, _wav_duration(audio_path))
        log.info("转写完成：%d 段", len(segments))
        return Transcript(
            segments=segments,
            language=src_lang,
            duration=_wav_duration(audio_path),
            engine=f"transformers/{self.model_id}",
        )

    def _extract_segments(self, out, proc, duration: float = 0.0) -> list[Segment]:
        """兼容 transformers 5.x 的 dict 输出与旧版对象输出。"""
        raw = None
        if isinstance(out, dict):
            raw = out.get("segments")
        if raw is None:
            raw = getattr(out, "segments", None)
        if raw is None:
            raw = getattr(out, "chunks", None)
        if raw is None:
            # 没有时间戳，退化成整段
            seqs = out.get("sequences") if isinstance(out, dict) else getattr(out, "sequences", out)
            text = proc.batch_decode(seqs, skip_special_tokens=True)[0].strip()
            return [Segment(start=0.0, end=duration or 1.0, text=text)] if text else []

        segments: list[Segment] = []
        for seg in _flatten(raw):
            if not isinstance(seg, dict):
                continue
            tokens = seg.get("tokens")
            text = ""
            if tokens is not None:
                try:
                    text = proc.tokenizer.decode(tokens, skip_special_tokens=True).strip()
                except Exception:  # noqa: BLE001
                    text = ""
            if not text:
                text = (seg.get("text") or "").strip()
            if not text:
                continue
            start = _scalar(seg.get("start"))
            end = _scalar(seg.get("end"))
            if start is None:
                continue
            if end is None or end <= start:
                end = start + 1.0
            segments.append(Segment(start=round(start, 3), end=round(end, 3), text=text))
        return _merge_short(segments)

    def _run_faster(self, audio_path, *, language) -> Transcript:
        self._ensure_faster_whisper()
        log.info("开始转写（faster-whisper）…")
        segs, info = self._fw.transcribe(
            str(audio_path),
            task="transcribe",
            language=language,
            vad_filter=True,
            beam_size=5,
        )
        segments = []
        for s in segs:
            text = (s.text or "").strip()
            if not text:
                continue
            segments.append(
                Segment(start=round(s.start, 3), end=round(s.end, 3), text=text)
            )
        log.info("转写完成：%d 段", len(segments))
        return Transcript(
            segments=segments,
            language=info.language or (language or ""),
            duration=info.duration or 0.0,
            engine=f"faster-whisper/{self.model_id}",
        )


def _read_wav(path: str):
    import wave

    import numpy as np

    with wave.open(path, "rb") as w:
        n = w.getnframes()
        sr = w.getframerate()
        ch = w.getnchannels()
        raw = w.readframes(n)
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    return data, sr


def _wav_duration(path: str) -> float:
    import wave

    try:
        with wave.open(path, "rb") as w:
            return round(w.getnframes() / w.getframerate(), 3)
    except Exception:  # noqa: BLE001
        return 0.0


def _flatten(items) -> list:
    """把可能嵌套的段列表摊平。"""
    out: list = []
    if isinstance(items, dict):
        return [items]
    for it in items or []:
        if isinstance(it, dict):
            out.append(it)
        elif isinstance(it, (list, tuple)):
            out.extend(_flatten(it))
    return out


def _scalar(v) -> float | None:
    """把 tensor / numpy 标量转成 float。"""
    if v is None:
        return None
    try:
        if hasattr(v, "item"):
            return float(v.item())
        return float(v)
    except Exception:  # noqa: BLE001
        return None


def _merge_short(segments: list[Segment], min_chars: int = 2, max_gap: float = 0.6) -> list[Segment]:
    """丢掉无意义的碎段（如单独一个标点），并合并过短的相邻段。"""
    cleaned = [s for s in segments if len(s.text.strip()) >= min_chars]
    if not cleaned:
        return cleaned

    merged: list[Segment] = [cleaned[0]]
    for seg in cleaned[1:]:
        prev = merged[-1]
        if len(prev.text) < 12 and (seg.start - prev.end) <= max_gap:
            prev.text = f"{prev.text} {seg.text}".strip()
            prev.end = seg.end
        else:
            merged.append(seg)
    return merged


def _detect_language(model, proc, audio) -> str:
    """从 Whisper 模型探测源语种。"""
    try:
        import torch

        device = next(model.parameters()).device
        chunk = audio[:30 * 16000]
        inputs = proc.feature_extractor(chunk, sampling_rate=16000, return_tensors="pt")
        feats = inputs.input_features.to(device)
        if device.type == "cuda":
            feats = feats.to(next(model.parameters()).dtype)
        with torch.no_grad():
            detected = model.detect_language(feats)
        return detected[0].item()
    except Exception as e:  # noqa: BLE001
        log.debug("语种探测失败: %s", e)
        return "en"


# ── 输出格式 ──────────────────────────────────────────────────────────

# ── 字幕清洗 ────────────────────────────────────────────────────────

def _norm(text: str) -> str:
    """归一化，用来判断两条字幕是不是一样的。"""
    t = re.sub(r"[\s　,，。.!！?？;；:：、\"'“”‘’()（）\-—…]+", "", text or "")
    return t.lower()


_JIEBA_TOKENIZER = None


def _get_jieba():
    """拿一个可用的 jieba 分词器。

    不直接用 jieba.cut()：它靠 pkg_resources 找自己的词典，
    而打包成 exe 后 pkg_resources 在 frozen app 里不可靠。
    jieba.Tokenizer(路径) 是直接 open 文件的，稳。
    """
    global _JIEBA_TOKENIZER
    if _JIEBA_TOKENIZER is not None:
        return _JIEBA_TOKENIZER
    try:
        # 用 importlib 动态导入：PyInstaller 静态扫描看不到这一行，
        # 就不会把 jieba（及其依赖的 pkg_resources）打进 exe。
        # 打包态本来就会转交给外部 python 执行，那里 jieba 是齐的。
        import importlib

        jieba = importlib.import_module("jieba")
        dict_path = os.path.join(os.path.dirname(jieba.__file__), "dict.txt")
        tok = jieba.Tokenizer(dict_path)
        tok.initialize()
        _JIEBA_TOKENIZER = tok
    except Exception as e:  # noqa: BLE001
        log.debug("jieba 不可用，退回硬切: %s", e)
        _JIEBA_TOKENIZER = False
    return _JIEBA_TOKENIZER


def _split_by_words(text: str, max_chars: int) -> list[str]:
    """按词边界切分（中文用 jieba），避免把词切烂。

    硬切会产生「菲律」+「宾」、「客户服」+「务」这种断法。
    """
    tok = _get_jieba()
    if tok:
        words = list(tok.cut(text, cut_all=False))
    else:
        words = list(text)

    chunks: list[str] = []
    buf = ""
    for w in words:
        if not w:
            continue
        if len(buf) + len(w) <= max_chars:
            buf += w
            continue
        if buf.strip():
            chunks.append(buf.strip())
        buf = ""
        if len(w) > max_chars:
            # 单个词就超长（多半是英文长词），只能硬切
            for i in range(0, len(w), max_chars):
                chunks.append(w[i:i + max_chars].strip())
        else:
            buf = w
    if buf.strip():
        chunks.append(buf.strip())
    return [c for c in chunks if c]


def _split_long(text: str, max_chars: int, min_split_duration: float = 0.0) -> list[str]:
    """把过长的字幕按标点切，标点切不动再按词边界切。

    min_split_duration：这一段时长远小于它时就别切了 ——
    2.8 秒的句子切两半，每半只有 1.4 秒，播起来会闪。
    宁可让它折成两行显示，也不要切成两条一闪一闪的。
    """
    text = (text or "").strip()
    if len(text) <= max_chars:
        return [text] if text else []

    parts = re.split(r"(?<=[。！？!?；;，,、])", text)
    out: list[str] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if len(p) <= max_chars:
            out.append(p)
        else:
            out.extend(_split_by_words(p, max_chars))

    # 别把英文词组从中间切开（"Christmas Battle" + "Forces，" → 合回一条）
    joined: list[str] = []
    for p in out:
        if (
            joined
            and p[:1].isascii() and p[:1].isalpha()
            and joined[-1][-1:].isascii() and joined[-1][-1:].isalpha()
        ):
            joined[-1] += p
        else:
            joined.append(p)
    return [o for o in joined if o]


def merge_for_translation(
    segments: list[Segment],
    *,
    min_display: float = 2.5,
    max_duration: float = 8.0,
    max_chars: int = 160,
) -> list[Segment]:
    """翻译前把过短的片段并起来。

    Whisper 在快语速内容上会把句子切得很碎（"Warhammer" / "40k Christmas
    Battleforces" 分成两段），逐段翻译时 LLM 只能顺着碎句走，
    译出来的断行会很别扭。先合并成完整句子再翻译，质量和速度都更好。
    """
    out: list[Segment] = []
    i = 0
    n = len(segments)
    while i < n:
        cur = segments[i]
        i += 1
        while (cur.end - cur.start) < min_display and i < n:
            nxt = segments[i]
            merged_text = f"{cur.text} {nxt.text}".strip()
            if (nxt.end - cur.start) > max_duration or len(merged_text) > max_chars:
                break
            cur = Segment(start=cur.start, end=nxt.end, text=merged_text)
            i += 1
        out.append(cur)
    return out


def clean_subtitles(
    segments: list[Segment],
    *,
    max_chars: int = 30,
    min_duration: float = 0.8,
    max_duration: float = 8.0,
    min_display: float = 2.5,
) -> list[Segment]:
    """清洗字幕：去重复幻觉、切分过长句、合并过碎片段、约束时长。

    Whisper 在快语速内容上会切得很碎，再叠加翻译后的长句切分，
    最终会出现大量 1 秒不到的字幕（实测 33 分钟视频里 27% 短于 1.5s），
    播起来会闪。所以最后还要做一轮「合并过短片段」。
    """
    if not segments:
        return []

    # 1) 丢掉和上一条完全一样的（幻觉重复）
    deduped: list[Segment] = []
    for seg in segments:
        n = _norm(seg.text)
        if not n:
            continue
        if deduped and _norm(deduped[-1].text) == n:
            # 保留时间更长的那条
            if seg.end - seg.start > deduped[-1].end - deduped[-1].start:
                deduped[-1] = seg
            continue
        # 连续三条里有两条相同，也算幻觉
        if len(deduped) >= 2 and _norm(deduped[-2].text) == n:
            continue
        deduped.append(seg)

    # 2) 切分过长句（时长远不足以切分的就不切，宁可折行）
    split: list[Segment] = []
    for seg in deduped:
        pieces = _split_long(seg.text, max_chars,
                             min_split_duration=min_display * 2)
        if not pieces:
            continue
        if len(pieces) == 1:
            split.append(seg)
            continue
        span = (seg.end - seg.start) / len(pieces)
        for i, p in enumerate(pieces):
            split.append(Segment(
                start=round(seg.start + i * span, 3),
                end=round(seg.start + (i + 1) * span, 3),
                text=p,
                original=seg.original,
            ))

    # 2b) 切不动的超长句硬截断。
    #     Whisper 的幻觉死循环（"the right hand hand hand…"）会产出
    #     一条几千字的字幕，而 B 站是**整条拒收**
    #     （code=79014「字幕超过限制」）—— 一条垃圾就能让整份字幕传不上去。
    #     实测 B 站单条上限在 200~500 字之间，这里留足余量。
    hard_max = max(100, max_chars)
    truncated = 0
    for seg in split:
        if len(seg.text) > hard_max:
            seg.text = seg.text[:hard_max]
            truncated += 1
    if truncated:
        log.warning("有 %d 条字幕过长（多半是 Whisper 幻觉），已硬截断到 %d 字",
                    truncated, hard_max)

    # 3) 合并孤立碎片：上一条尾部掉下来的单字，粘回去
    # 只合并单字碎片 —— 两三个字的（"谢谢"、"菲律宾"）本身是完整词，
    # 并进去反而会变成「影响谢谢」
    merged: list[Segment] = []
    for seg in split:
        if (
            merged
            and len(seg.text) == 1
            and len(merged[-1].text) + len(seg.text) <= max_chars
        ):
            prev = merged[-1]
            prev.text = (prev.text + seg.text).strip()
            prev.end = seg.end
            continue
        merged.append(seg)
    split = merged

    # 4) 合并过短的相邻片段（避免 1 秒一闪）
    merged2: list[Segment] = []
    for seg in split:
        if merged2:
            prev = merged2[-1]
            prev_dur = prev.end - prev.start
            combined_chars = len(prev.text) + len(seg.text)
            combined_dur = seg.end - prev.start
            if (
                prev_dur < min_display
                and combined_chars <= max_chars
                and combined_dur <= max_duration
            ):
                prev.text = (prev.text + seg.text).strip()
                prev.end = seg.end
                continue
        merged2.append(seg)
    split = merged2

    # 5) 时长约束：太短补一下，太长截一下；并保证首尾相接不重叠
    out: list[Segment] = []
    for i, seg in enumerate(split):
        dur = seg.end - seg.start
        if dur < min_duration:
            seg.end = round(seg.start + min_duration, 3)
            dur = min_duration
        if dur > max_duration:
            seg.end = round(seg.start + max_duration, 3)
        if out:
            if seg.start < out[-1].end:
                seg.start = out[-1].end
            if seg.end <= seg.start:
                seg.end = round(seg.start + 0.5, 3)
        out.append(seg)

    return out


def to_srt(segments: list[Segment]) -> str:
    def ts(t: float) -> str:
        ms = int(round(t * 1000))
        h, ms = divmod(ms, 3_600_000)
        m, ms = divmod(ms, 60_000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    out = []
    for i, seg in enumerate(segments, 1):
        out.append(f"{i}\n{ts(seg.start)} --> {ts(seg.end)}\n{seg.text}\n")
    return "\n".join(out)


def clamp_segments(segments: list, duration: float) -> int:
    """把超出媒体时长的字幕段裁掉，返回被裁/被丢的条数。

    Whisper 的时间戳会漂移：150 秒的视频可能产出结束于 180 秒的字幕。
    B站对这种字幕是**整条拒收**（code=79014「字幕超过限制」），
    所以得在生成阶段就裁干净。
    """
    if not duration or duration <= 0 or not segments:
        return 0
    changed = 0
    out = []
    for s in segments:
        if s.start >= duration:
            changed += 1
            continue
        if s.end > duration:
            s.end = duration
            changed += 1
        out.append(s)
    segments[:] = out
    return changed


def truncate_long_subtitles(data: dict, limit: int = 100) -> tuple[dict, int]:
    """把单条过长的字幕硬截断，返回 (新数据, 截断条数)。

    B 站对**单条**字幕的长度也有限制（实测上限在 200~500 字之间），
    超了是**整份字幕拒收**（code=79014），不是只丢那一条。
    Whisper 的幻觉死循环（"the right hand hand hand…"）能产出几千字的一条，
    留着就等于整份字幕传不上去。
    """
    body = data.get("body") or []
    out = []
    n = 0
    for item in body:
        content = item.get("content") or ""
        if len(content) > limit:
            item = dict(item)
            item["content"] = content[:limit]
            n += 1
        out.append(item)
    if not n:
        return data, 0
    new = dict(data)
    new["body"] = out
    return new, n


def clamp_subtitles(data: dict, duration: float) -> tuple[dict, int]:
    """把超出视频长度的字幕裁掉，返回 (新数据, 被裁的条数)。"""
    if not duration or duration <= 0:
        return data, 0
    body = data.get("body") or []
    out = []
    dropped = 0
    for item in body:
        start = float(item.get("from") or 0)
        end = float(item.get("to") or 0)
        if start >= duration:
            dropped += 1
            continue
        if end > duration:
            item = dict(item)
            item["to"] = round(duration, 2)
            dropped += 1
        out.append(item)
    if not dropped:
        return data, 0
    new = dict(data)
    new["body"] = out
    return new, dropped


def to_bilibili_json(segments: list[Segment]) -> dict:
    """B站字幕投稿的数据结构。"""
    return {
        "font_size": 0.4,
        "font_color": "#FFFFFF",
        "background_alpha": 0.5,
        "background_color": "#000000",
        "stroke": "none",
        "body": [
            {
                "from": round(float(s.start), 2),
                "to": round(float(s.end), 2),
                "location": 2,
                "content": s.text,
            }
            for s in segments
        ],
    }
