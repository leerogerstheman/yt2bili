"""估算每天的 LLM token 用量。

从真实数据推：
  · 每条视频的字幕段数（发布记录里有）
  · 每批 15 条送进 LLM 的实际文本长度 → 输入 token
  · 中文译文长度 → 输出 token
  · 标题汉化 / 简介 / 标签 各一次调用的输入输出

Usage: python scripts\\estimate_llm_usage.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.config import Config  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def approx_tokens(text: str) -> int:
    """粗略 token 估算：英文按 ~4 字符/token，中文按 ~1.5 字符/token。"""
    t = text or ""
    cjk = sum(1 for c in t if "\u4e00" <= c <= "\u9fff")
    other = len(t) - cjk
    return int(other / 4 + cjk / 1.5) + 4


def main() -> int:
    cfg = Config.load()
    batch_lines = int(cfg.get("localize.llm.batch_lines", 15) or 15)
    max_tokens = int(cfg.get("localize.llm.max_tokens", 12000) or 12000)
    sys_prompt = translator_prompt = ""
    try:
        from yt2bili.translator import LLMTranslator
        sys_prompt = LLMTranslator.SYSTEM_PROMPT
    except Exception:  # noqa: BLE001
        pass

    # ── 1) 字幕段数分布 ────────────────────────────────────────
    segs = []
    # 优先用**真实发布记录**里的段数（日志「字幕轨上传成功（zh, N 条）」），
    # 那才是实际投出去的视频的字幕长度；
    # work/ 里残留的那几条都是长视频，会把平均值拉高。
    log0 = ROOT / "logs" / "yt2bili.log"
    if log0.exists():
        for m in re.finditer(r"字幕轨上传成功（zh,\s*(\d+)\s*条）",
                             log0.read_text(encoding="utf-8", errors="replace")):
            segs.append(int(m.group(1)))
    if not segs:
      for p in (ROOT / "work").glob("*/subtitle.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            n = len(d.get("body") or [])
            if n:
                segs.append(n)
        except Exception:  # noqa: BLE001
            continue
    segs.sort()
    avg_seg = sum(segs) / len(segs) if segs else 30
    print(f"字幕段数样本 {len(segs)} 条  平均 {avg_seg:.1f} 段"
          f"（中位 {segs[len(segs)//2] if segs else '-'}）")

    # ── 2) 每批的输入输出 token ──────────────────────────────────
    # 用真实的字幕文本估算（取 work 里的样本）
    sample_en: list[str] = []
    for p in list((ROOT / "work").glob("*/subtitle.json"))[:1]:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            for it in (d.get("body") or [])[:batch_lines]:
                sample_en.append(str(it.get("content") or ""))
        except Exception:  # noqa: BLE001
            continue
    if not sample_en:
        sample_en = ["This is a sample English subtitle line for estimation purposes."] * batch_lines

    sys_in = approx_tokens(sys_prompt)
    batch_in = sys_in + approx_tokens(json.dumps(sample_en, ensure_ascii=False, indent=2))
    # 输出：每条中文约等于英文长度的 60%
    batch_out = int(approx_tokens("".join(sample_en)) * 0.6)

    batches_per_video = max(1, -(-avg_seg // batch_lines))
    sub_in = batch_in * batches_per_video
    sub_out = batch_out * batches_per_video

    # ── 3) 元信息（标题 / 简介 / 标签）──────────────────────────
    title_in = 120
    title_out = 40
    desc_in = 1400          # 500 字中文字幕当素材
    desc_out = 350
    tags_in = 700
    tags_out = 120
    meta_in = title_in + desc_in + tags_in
    meta_out = title_out + desc_out + tags_out

    per_video_in = sub_in + meta_in
    per_video_out = sub_out + meta_out

    daily = int(cfg.get("upload.auto_daily_limit", 45) or 45)
    print()
    print(f"每条视频：{batches_per_video} 批字幕 + 3 次元信息调用")
    print(f"  输入 ≈ {per_video_in:,} token    输出 ≈ {per_video_out:,} token")
    print(f"  合计   ≈ {per_video_in + per_video_out:,} token/条")
    print()
    print(f"按每天 {daily} 条算：")
    print(f"  输入 ≈ {per_video_in * daily:,} token/天")
    print(f"  输出 ≈ {per_video_out * daily:,} token/天")
    print(f"  合计 ≈ {(per_video_in + per_video_out) * daily:,} token/天")
    print()
    print(f"（max_tokens 设的是 {max_tokens:,}，但实际输出远小于它 —— "
          f"那只是防截断的上限，不是消耗）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
