"""第一梯队改动的单测：标题清洗 / 字幕清洗 / 免转码判定 / 缩略图封面 / 失败重试。

Usage: python scripts/test_opt.py
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import download, localize, upload  # noqa: E402
from yt2bili.state import StateStore, STATUS_FAILED  # noqa: E402

FFMPEG = Path(r"D:\ffmpeg\bin\ffmpeg.exe")
FFPROBE = Path(r"D:\ffmpeg\bin\ffprobe.exe")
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


FIXTURE_DIR = Path(r"F:\yt2bili\tests\fixtures")
FIXTURE_VIDEO = FIXTURE_DIR / "zoo.mp4"
FIXTURE_THUMB = FIXTURE_DIR / "zoo.jpg"
FIXTURE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def ensure_fixtures() -> None:
    """需要时自动下载测试素材（19 秒的小视频），让测试自包含。"""
    if FIXTURE_VIDEO.exists() and FIXTURE_THUMB.exists():
        return
    import subprocess
    import sys as _sys

    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    print("  下载测试素材…")
    cmd = [
        _sys.executable, "-m", "yt_dlp",
        "--proxy", "http://127.0.0.1:7890", "--no-warnings",
        "-f", "bv*+ba/b", "--ffmpeg-location", r"D:\ffmpeg\bin",
        "--merge-output-format", "mp4",
        "--write-thumbnail", "--convert-thumbnails", "jpg",
        "-o", str(FIXTURE_DIR / "zoo.%(ext)s"), FIXTURE_URL,
    ]
    subprocess.run(cmd, capture_output=True, timeout=300)


def test_title():
    print("\n=== 标题清洗 ===")
    cases = [
        ("  Hello   World  ", "Hello World"),
        ("#AI #Tech 排行", "AI Tech 排行"),
        ("标题\n换行\t制表", "标题 换行 制表"),
        ("🎬 电影解说 🎬", "🎬 电影解说 🎬"),
        ("全角　空格", "全角 空格"),
        ("a" * 200, "a" * 80),
        ("", "未命名视频"),
    ]
    for raw, want in cases:
        got = upload.sanitize_title(raw)
        check(f"{raw[:24]!r} -> {got[:30]!r}", got == want, f"期望 {want[:30]!r}")


def test_subtitles():
    print("\n=== 字幕清洗 ===")
    segs = [
        localize.Segment(0.0, 4.0, "好了,我们到了,大象之一"),
        localize.Segment(4.0, 8.0, "这些家伙最酷的就是他们有"),
        localize.Segment(8.0, 12.0, "真的,真的,真的,真的,非常长"),
        localize.Segment(12.0, 12.2, "真的,真的,真的,真的,非常长"),
        localize.Segment(12.2, 16.0, "防线,这很酷。"),
        localize.Segment(16.0, 16.3, "短"),
        localize.Segment(16.3, 30.0, "这是一句非常非常非常非常长的话用来测试切分逻辑看看它会被拆成好几段才对"),
    ]
    out = localize.clean_subtitles(segs, max_chars=20)
    print(f"    {len(segs)} 段 -> {len(out)} 段")
    for s in out:
        print(f"      [{s.start:6.2f}→{s.end:6.2f}] {s.text}")
    texts = [s.text for s in out]
    check("重复段被去掉", "真的,真的,真的,真的,非常长" in texts
          and sum(1 for t in texts if t == "真的,真的,真的,真的,非常长") == 1)
    check("所有字幕不超过 max_chars", all(len(t) <= 20 for t in texts),
          f"最长 {max((len(t) for t in texts), default=0)}")
    check("过短字幕被补足时长", all(s.end - s.start >= 0.8 for s in out))
    check("超长段被切开", any(len(t) <= 20 for t in texts) and len(out) > len(segs) - 2)
    check("时间轴不重叠", all(out[i].end <= out[i + 1].start + 1e-6
                          for i in range(len(out) - 1)))


def test_transcode_skip():
    print("\n=== 免转码判定 ===")
    src = FIXTURE_VIDEO
    if not src.exists():
        print("  (跳过：没有测试视频)")
        return
    info = download.probe_streams(src, FFPROBE)
    print(f"    探测结果: {info}")
    must, why = download.needs_transcode(src, ffprobe=FFPROBE, max_height=1080)
    print(f"    需要转码? {must}  原因: {why}")
    check("AV1/Opus 源判定为需要转码", must is True)

    # 造一个已经是 h264+aac 的文件，验证能免转码
    tmp = Path(tempfile.mkdtemp())
    try:
        h264 = tmp / "h264.mp4"
        r = download.transcode(src, h264, ffmpeg=FFMPEG, encoder="libx264",
                                crf=28, preset="ultrafast")
        info2 = download.probe_streams(r, FFPROBE)
        print(f"    转码后: {info2}")
        must2, why2 = download.needs_transcode(r, ffprobe=FFPROBE, max_height=1080)
        print(f"    需要转码? {must2}  原因: {why2}")
        check("H.264/AAC 源判定为免转码", must2 is False)
        if not must2:
            out = tmp / "remux.mp4"
            download.remux(r, out, ffmpeg=FFMPEG)
            i3 = download.probe_streams(out, FFPROBE)
            check("remux 后编码不变", i3.get("video_codec") == "h264"
                  and i3.get("audio_codec") == "aac", str(i3))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cover_from_thumb():
    print("\n=== 缩略图做封面 ===")
    thumb = FIXTURE_THUMB
    if not thumb.exists():
        print("  (跳过：没有缩略图)")
        return
    tmp = Path(tempfile.mkdtemp())
    try:
        out = download.cover_from_thumb(thumb, tmp / "cover.jpg", ffmpeg=FFMPEG, ratio="16:10")
        info = download.probe_streams(out, FFPROBE)
        print(f"    封面: {info}")
        check("封面生成成功", out.exists())
        check("封面比例 16:10", abs((info.get("width") or 0) / max(1, info.get("height") or 1) - 1.6) < 0.05,
              f"{info.get('width')}x{info.get('height')}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_retry_state():
    print("\n=== 失败重试 ===")
    tmp = Path(tempfile.mkdtemp())
    try:
        db = tmp / "s.db"
        st = StateStore(db)
        st.upsert_video("v1", status=STATUS_FAILED, url="https://x/1", error="boom")
        rec = st.get_video("v1")
        check("attempts 字段存在", rec is not None and rec.attempts == 0)
        st.upsert_video("v1", status=STATUS_FAILED, error="boom2", attempts=1)
        rec = st.get_video("v1")
        check("attempts 可累加", rec.attempts == 1, f"attempts={rec.attempts}")
        cols = [r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(videos)")]
        check("数据库有 attempts 列", "attempts" in cols)
        st.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    print("第一梯队单测")
    print("=" * 60)
    ensure_fixtures()
    test_title()
    test_subtitles()
    test_transcode_skip()
    test_cover_from_thumb()
    test_retry_state()
    print("\n" + "=" * 60)
    print(f"通过 {OK} 项，失败 {FAIL} 项")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
