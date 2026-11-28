"""本地化链路单测：音频 → Whisper 转写 → 翻译成中文 → SRT / B站 JSON。

Usage: python test_localize.py [视频路径] [秒数]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import download, localize, translator  # noqa: E402

FFMPEG = Path(os.environ.get("FFMPEG", r"D:\ffmpeg\bin\ffmpeg.exe"))
# 仓库自带的测试夹具（tests/fixtures/zoo.mp4），不再依赖具体机器的 work 目录
DEFAULT_VIDEO = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "zoo.mp4"


def main() -> int:
    video = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_VIDEO
    seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 60
    if not video.exists():
        print(f"找不到测试视频: {video}")
        return 1

    tmp = Path(r"F:\yt2bili\work\_localize_test")
    tmp.mkdir(parents=True, exist_ok=True)
    audio = tmp / "clip.wav"

    cmd = [str(FFMPEG), "-y", "-t", str(seconds), "-i", str(video),
           "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(audio)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print("抽音频失败:\n", "\n".join(r.stderr.splitlines()[-8:]))
        return 1
    print(f"音频: {audio} ({audio.stat().st_size/1024:.0f} KB, {seconds}s)")

    tr = localize.Transcriber(
        engine="transformers",
        model="openai/whisper-large-v3-turbo",
        device="cuda",
    )
    t0 = time.time()
    ts = tr.transcribe(audio, language="en")
    t_transcribe = time.time() - t0
    print(f"\n转写 {t_transcribe:.1f}s → {len(ts.segments)} 段")

    tr_obj, chain = translator.build_translator({"localize": {"device": "cuda"}})
    t0 = time.time()
    zh = tr_obj.translate([s.text for s in ts.segments])
    t_translate = time.time() - t0
    print(f"翻译({chain}) {t_translate:.1f}s")

    print("─" * 68)
    for s, z in zip(ts.segments, zh):
        print(f"  [{s.start:6.2f}→{s.end:6.2f}] EN: {s.text}")
        print(f"  {'':16}ZH: {z}")
    print("─" * 68)

    for seg, z in zip(ts.segments, zh):
        seg.original = seg.text
        seg.text = z.strip()

    srt = tmp / "out.srt"
    srt.write_text(localize.to_srt(ts.segments), encoding="utf-8")
    bjson = tmp / "out.json"
    bjson.write_text(
        json.dumps(localize.to_bilibili_json(ts.segments), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"SRT  : {srt}")
    print(f"JSON : {bjson}")
    print("\nSRT 前 9 行:")
    print("\n".join(srt.read_text(encoding="utf-8").splitlines()[:9]))
    print("\nB站 JSON 片段:")
    print(json.dumps(json.loads(bjson.read_text(encoding='utf-8'))["body"][:2],
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
