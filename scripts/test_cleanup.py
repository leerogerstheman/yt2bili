"""本地清理的单测。

重点是「保留工作目录」那条路（字幕没挂上时要留着字幕文件重传）：
  · 转码出来的 upload.mp4 必须删 —— 它是最大的一个（2~4GB），
    以前漏删了，留一条就是 2GB 磁盘
  · 字幕文件必须留（留着才能补传）

Usage: python scripts/test_cleanup.py
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import cleanup  # noqa: E402
from yt2bili.config import Config  # noqa: E402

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


def _cfg(tmp: Path, **kw) -> Config:
    base = {
        "cleanup.enabled": True,
        "cleanup.delete_video": True,
        "cleanup.delete_audio": True,
        "cleanup.delete_subtitle": True,
        "cleanup.delete_cover": True,
        "cleanup.delete_workdir": True,
        "cleanup.keep_manifest": True,
        "cleanup.manifest": str(tmp / "manifest.jsonl"),
    }
    base.update(kw)
    return Config.load(overrides=base)


def test_keep_workdir_deletes_big_files(tmp: Path) -> None:
    print("\n[1] 保留工作目录时：大文件删掉，字幕留着")
    cfg = _cfg(tmp)
    wd = tmp / "vid1"
    wd.mkdir(parents=True, exist_ok=True)
    files = {
        "video": str(wd / "orig.mp4"),
        "upload_video": str(wd / "upload.mp4"),
        "audio": str(wd / "audio.wav"),
        "srt": str(wd / "subtitle.srt"),
        "subtitle_json": str(wd / "subtitle.json"),
        "cover": str(wd / "cover.jpg"),
        "thumb": str(wd / "thumb.jpg"),
        "info_json": str(wd / "x.info.json"),
        "workdir_keep": "1",
    }
    for f in files.values():
        if f.endswith("workdir_keep"):
            continue
        Path(f).write_bytes(b"x" * 100)

    cleanup.cleanup_item(wd, files, cfg, manifest_path=cfg.get("cleanup.manifest"),
                         record={"video_id": "vid1", "bvid": "BV1T"})

    check("原始下载删了", not Path(files["video"]).exists())
    check("转码视频删了（以前漏了，一条就 2GB）",
          not Path(files["upload_video"]).exists())
    check("音频删了", not Path(files["audio"]).exists())
    check("封面删了", not Path(files["cover"]).exists())
    check("元数据删了", not Path(files["info_json"]).exists())
    check("字幕留着（要补传）", Path(files["subtitle_json"]).exists())
    check("srt 留着", Path(files["srt"]).exists())
    check("工作目录还在", wd.exists())


def test_normal_path_deletes_everything(tmp: Path) -> None:
    print("\n[2] 正常路径：整个工作目录删掉")
    cfg = _cfg(tmp)
    wd = tmp / "vid2"
    wd.mkdir(parents=True, exist_ok=True)
    files = {
        "video": str(wd / "orig.mp4"),
        "upload_video": str(wd / "upload.mp4"),
        "subtitle_json": str(wd / "subtitle.json"),
    }
    for f in files.values():
        Path(f).write_bytes(b"x" * 100)
    cleanup.cleanup_item(wd, files, cfg, manifest_path=cfg.get("cleanup.manifest"),
                         record={"video_id": "vid2", "bvid": "BV2T"})
    check("工作目录没了", not wd.exists())


def test_delete_video_off_keeps_upload(tmp: Path) -> None:
    print("\n[3] 关掉 delete_video 时，转码视频也要留着")
    cfg = _cfg(tmp, **{"cleanup.delete_video": False})
    wd = tmp / "vid3"
    wd.mkdir(parents=True, exist_ok=True)
    files = {
        "video": str(wd / "orig.mp4"),
        "upload_video": str(wd / "upload.mp4"),
        "workdir_keep": "1",
    }
    for f in files.values():
        if f.endswith("workdir_keep"):
            continue
        Path(f).write_bytes(b"x" * 100)
    cleanup.cleanup_item(wd, files, cfg, manifest_path=cfg.get("cleanup.manifest"))
    check("原始下载留着", Path(files["video"]).exists())
    check("转码视频也留着", Path(files["upload_video"]).exists())


def test_purge_workdir(tmp: Path) -> None:
    print("\n[5] purge_workdir：把白占磁盘的工作目录整个删掉")
    cfg = _cfg(tmp)
    wd = tmp / "vid5"
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "orig.mp4").write_bytes(b"x" * 100)
    (wd / "upload.mp4").write_bytes(b"x" * 100)
    check("purge 之后目录没了", cleanup.purge_workdir(wd, cfg) is True)
    check("目录不存在了", not wd.exists())

    check("目录本来就不在时也不报错",
          cleanup.purge_workdir(tmp / "nope", cfg) is False)

    # 用户说「别删」就不删
    cfg_keep = _cfg(tmp, **{"cleanup.delete_workdir": False})
    wd2 = tmp / "vid5b"
    wd2.mkdir(parents=True, exist_ok=True)
    (wd2 / "a.mp4").write_bytes(b"x")
    check("delete_workdir=false 时保留", cleanup.purge_workdir(wd2, cfg_keep) is False)
    check("目录还在", wd2.exists())


def test_skip_cleanup_keeps_published(tmp: Path) -> None:
    print("\n[6] 跳过时：没投过的删目录，投过的留着补字幕")
    from yt2bili.pipeline import Pipeline
    from yt2bili.state import StateStore

    cfg = Config.load(overrides={
        "state.db": str(tmp / "s.db"),
        "workdir": str(tmp / "work"),
        "logdir": str(tmp / "logs"),
        "cleanup.enabled": True,
        "cleanup.delete_video": True,
        "cleanup.delete_workdir": True,
        "upload.enabled": False,
    })
    st = StateStore(cfg.db_path)
    pipe = Pipeline(cfg, st)

    wd = tmp / "work" / "vidA"
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "a.mp4").write_bytes(b"x" * 100)
    st.upsert_video("vidA", status="discovered", title="t", url="https://x")
    rec = st.get_video("vidA")
    pipe._skip_cleanup(wd, {}, rec)       # 没投过
    check("没投过的：目录删了", not wd.exists())

    wd2 = tmp / "work" / "vidB"
    wd2.mkdir(parents=True, exist_ok=True)
    (wd2 / "b.mp4").write_bytes(b"x" * 100)
    (wd2 / "subtitle.srt").write_text("x", encoding="utf-8")
    st.upsert_video("vidB", status="discovered", bvid="BV1pub",
                    title="t", url="https://x")
    rec2 = st.get_video("vidB")
    pipe._skip_cleanup(wd2, {}, rec2)      # 已投过，留着补字幕
    check("已投过的：目录留着（要补传字幕）", wd2.exists())
    check("已投过的：字幕也留着", (wd2 / "subtitle.srt").exists())
    st.close()


def test_delivery_log(tmp: Path) -> None:
    print("\n[4] 投递日志：栏目 / 原标题 / 译标题 / 原链接 / B站链接")
    manifest = tmp / "manifest.jsonl"
    cfg = _cfg(tmp)
    record = {
        "video_id": "abc123",
        "bvid": "BV1zz",
        "section": "守望先锋与炉石",
        "title_orig": "Hearthstone Patch 40 Balance",
        "title_zh": "炉石传说 40 版本平衡调整",
        "source_channel": "某个UP主",
        "source_views": 123456,
        "source_url": "https://www.youtube.com/watch?v=abc123",
        "url": "https://www.bilibili.com/video/BV1zz",
    }
    cleanup.append_manifest(manifest, record)
    # 日志位置跟着 manifest 走（同级 logs/），不能写死全局路径 ——
    # 否则单测会把假记录写进真实的投递日志。
    log_path = tmp / "logs" / "delivery.log"
    check("投递日志写出来了", log_path.exists())
    text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    check("记了栏目", "栏目=守望先锋与炉石" in text, text[:60])
    check("记了原标题", "Hearthstone Patch 40 Balance" in text)
    check("记了翻译标题", "炉石传说 40 版本平衡调整" in text)
    check("记了原视频链接", "https://www.youtube.com/watch?v=abc123" in text)
    check("记了B站链接", "https://www.bilibili.com/video/BV1zz" in text)
    check("记了播放量", "123,456" in text)
    check("记了投递时间", time.strftime("%Y-%m-%d") in text, text[:40])

    # 正常投稿路径（cleanup_item）也要写
    wd = tmp / "vid4"
    wd.mkdir(parents=True, exist_ok=True)
    cleanup.cleanup_item(wd, {}, cfg, manifest_path=cfg.get("cleanup.manifest"),
                         record={**record, "bvid": "BV2zz"})
    text2 = log_path.read_text(encoding="utf-8")
    check("cleanup_item 也写投递日志", "BV2zz" in text2)
    check("manifest 也记了（程序回溯用）",
          "BV2zz" in Path(cfg.get("cleanup.manifest")).read_text(encoding="utf-8"))


def main() -> int:
    print("=== 本地清理 ===")
    with tempfile.TemporaryDirectory(prefix="yt2bili_clean_") as td:
        tmp = Path(td)
        test_keep_workdir_deletes_big_files(tmp)
        test_normal_path_deletes_everything(tmp)
        test_delete_video_off_keeps_upload(tmp)
        test_delivery_log(tmp)
        test_purge_workdir(tmp)
        test_skip_cleanup_keeps_published(tmp)
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
