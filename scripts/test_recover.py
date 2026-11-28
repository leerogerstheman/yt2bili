"""启动恢复（recover_stale）的单测 —— 防重复投稿的核心防线。

背景（2026-10-22 实跑定位）：
  一天里 4 条视频被投了两次。逐条对日志后发现，**每一条重复的前一秒
  都是一次守护进程重启**，重启日志都是：
      恢复中断的视频 xxx（uploading -> discovered）
  也就是：守护进程在「状态置为 uploading」和「记下 bvid」之间被重启，
  新实例看到 uploading 就当成「没投过」重新投了一遍。

  B 站的删稿接口全是 404，重复稿只能人去创作中心手动删；
  而漏投只要人手动重投就行。所以这里的原则是：
      uploading 的视频**只对账，永不自动重投**。

另外两个配套修复：
  * 转码改成「写临时文件 + 原子改名」，防止残留 ffmpeg 把文件写坏
  * 启动时清理上一轮残留的 ffmpeg / yt-dlp 进程

Usage: python scripts/test_recover.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import download  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.daemon import Daemon  # noqa: E402
from yt2bili.state import StateStore  # noqa: E402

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


def _status(st: StateStore, vid: str) -> str:
    for v in st.list_videos(["discovered", "downloading", "downloaded",
                              "localizing", "localized", "uploading",
                              "uploaded", "cleaned", "failed", "skipped"]):
        if v.video_id == vid:
            return v.status
    return ""


def _iso_cfg(tmp: Path) -> Config:
    """隔离的配置。

    必须隔离 logdir 和 cleanup.manifest：
      · logs 目录里可能有 daemon.pause 暂停标记，守护进程一读到就暂停；
      · manifest 指向真实的投稿记录，限频闸门会按「今天已投几条」
        判断，于是生产在投稿时测试就红。
    这两个坑都踩过一次（测试全绿是因为当时恰好没暂停、没投稿）。
    """
    return Config.load(overrides={
        "logdir": str(tmp / "logs"),
        "state.db": str(tmp / "state.db"),
        "workdir": str(tmp / "work"),
        "cleanup.manifest": str(tmp / "manifest.jsonl"),
        "upload.daily_limit": 0,
        "upload.min_interval_minutes": 0,
        "upload.publish_hours": "",
        # 这些用例测的是「滚动队列 + 失败重试」的老路径；
        # 每日名单模式下失败不重试、也不看名单外的视频，会把断言全部带偏。
        "plan.enabled": False,
    })


def test_recover_never_requeues_uploading(tmp: Path) -> None:
    print("\n[1] uploading 的视频恢复后绝不能变回 discovered")
    db = tmp / "state.db"
    st = StateStore(str(db))
    st.upsert_video("vid_uploading", status="uploading",
                    title="正在上传的那条", meta={"webpage_url": "https://x/1"})
    st.upsert_video("vid_uploading_en", status="uploading",
                    title="A Video That Is Currently Uploading",
                    meta={"webpage_url": "https://x/2"})
    st.close()

    cfg = _iso_cfg(tmp)
    d = Daemon(cfg)
    d.state.close()          # 关掉 __init__ 里开的那个（否则临时目录删不掉）
    d.state = StateStore(str(db))
    # 不联网：直接让对账失败（这正是「查不到」时最危险的情况）
    d._reconcile_published = lambda rec: ""  # type: ignore[assignment]
    d.recover_stale()
    st2 = StateStore(str(db))
    got = _status(st2, "vid_uploading")
    got_en = _status(st2, "vid_uploading_en")
    st2.close()
    check("英文标题的 uploading 保持不变", got_en == "uploading", f"实际 {got_en!r}")
    check("英文标题的没有被改回 discovered", got_en != "discovered", f"实际 {got_en!r}")
    check("中文标题的命中语言白名单直接跳过", got == "skipped", f"实际 {got!r}")
    check("被跳过的也没被改回 discovered", got != "discovered", f"实际 {got!r}")
    st.close()
    d.state.close()


def test_recover_resets_pre_upload_states(tmp: Path) -> None:
    print("\n[2] 还没投稿的中间状态要放回队列（重做不产生重复稿）")
    db = tmp / "state2.db"
    st = StateStore(str(db))
    for vid, stt in (("vid_dl", "downloading"), ("vid_dled", "downloaded"),
                     ("vid_loc", "localizing"), ("vid_lod", "localized")):
        st.upsert_video(vid, status=stt, title=vid)
    st.close()

    cfg = _iso_cfg(tmp)
    d = Daemon(cfg)
    d.state.close()          # 关掉 __init__ 里开的那个（否则临时目录删不掉）
    d.state = StateStore(str(db))
    d._reconcile_published = lambda rec: ""  # type: ignore[assignment]
    n = d.recover_stale()
    st2 = StateStore(str(db))
    check("四条都放回队列", n == 4, f"恢复 {n} 条")
    for vid in ("vid_dl", "vid_dled", "vid_loc", "vid_lod"):
        got = _status(st2, vid)
        check(f"{vid} -> discovered", got == "discovered", f"实际 {got!r}")
    st2.close()
    d.state.close()


def test_recover_reconciles_published(tmp: Path) -> None:
    print("\n[3] uploading 但 B 站已查到 → 补记 bvid，不重投")
    db = tmp / "state3.db"
    st = StateStore(str(db))
    st.upsert_video("vid_done", status="uploading", title="已经投出去了",
                    meta={"title": "已经投出去了",
                          "webpage_url": "https://youtu.be/vid_done"})
    st.close()

    cfg = _iso_cfg(tmp)
    d = Daemon(cfg)
    d.state.close()          # 关掉 __init__ 里开的那个（否则临时目录删不掉）
    d.state = StateStore(str(db))
    # 只把「查 B 站」这一步换掉，真正的对账逻辑照跑（它会写状态）
    from yt2bili import upload as up_mod
    orig = up_mod.find_existing_archive
    up_mod.find_existing_archive = lambda *a, **k: "BV1TESTRECOVER"  # type: ignore[assignment]
    try:
        d.recover_stale()
    finally:
        up_mod.find_existing_archive = orig  # type: ignore[assignment]
    st2 = StateStore(str(db))
    got = _status(st2, "vid_done")
    check("状态不再是 uploading", got != "uploading", f"实际 {got!r}")
    check("被标记成 cleaned（已投稿）", got == "cleaned", f"实际 {got!r}")
    st2.close()
    d.state.close()


def test_transcode_atomic(tmp: Path) -> None:
    print("\n[4] 转码走「临时文件 + 原子改名」，不往目标文件直接写")
    src = tmp / "src.mp4"
    dst = tmp / "upload.mp4"
    # 造一个最小可解码的视频
    import subprocess
    ffmpeg = r"D:\ffmpeg\bin\ffmpeg.exe"
    if not Path(ffmpeg).exists():
        print("  ⚠️ 没有 ffmpeg，跳过转码测试")
        return
    subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=5:duration=1",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-shortest", str(src)],
        capture_output=True, timeout=120,
    )
    if not src.exists():
        print("  ⚠️ 造样片失败，跳过转码测试")
        return

    download.transcode(src, dst, ffmpeg=ffmpeg, encoder="libx264",
                       preset="ultrafast", crf=30, copy_video=False)
    check("目标文件生成", dst.exists() and dst.stat().st_size > 0,
          f"{dst.stat().st_size if dst.exists() else 0} 字节")
    leftovers = [p.name for p in tmp.iterdir() if ".part" in p.name]
    check("没有残留的临时文件", not leftovers, str(leftovers))

    # 产物必须是能正常解码的（之前残留 ffmpeg 并发写坏的典型症状：
    # H.264 报 Invalid NAL unit size、音频解码错误率 99%）
    import subprocess as sp
    r = sp.run([ffmpeg, "-v", "error", "-i", str(dst), "-f", "null", "-"],
               capture_output=True, text=True, timeout=120)
    check("产物能完整解码（无错误输出）", r.returncode == 0 and not r.stderr.strip(),
          (r.stderr or "")[:200])


def test_extract_audio_atomic(tmp: Path) -> None:
    print("\n[5] 抽音频同样走临时文件")
    src = tmp / "src.mp4"
    wav = tmp / "audio.wav"
    import subprocess
    ffmpeg = r"D:\ffmpeg\bin\ffmpeg.exe"
    if not src.exists() or not Path(ffmpeg).exists():
        print("  ⚠️ 跳过")
        return
    download.extract_audio(src, wav, ffmpeg=ffmpeg)
    check("wav 生成", wav.exists() and wav.stat().st_size > 1024,
          f"{wav.stat().st_size if wav.exists() else 0} 字节")
    leftovers = [p.name for p in tmp.iterdir() if ".part" in p.name]
    check("没有残留的临时文件", not leftovers, str(leftovers))


def test_orphan_cleanup_exists(tmp: Path) -> None:
    print("\n[6] 启动时要清理残留的 ffmpeg / yt-dlp")
    cfg = _iso_cfg(tmp)
    d = Daemon(cfg)
    d.state.close()          # 别把临时目录里的 state.db 占着
    check("有 _kill_orphan_workers 方法", hasattr(d, "_kill_orphan_workers"))
    import inspect
    src = inspect.getsource(Daemon.run)
    check("run() 里调用了它", "_kill_orphan_workers" in src)


def test_failed_retried_first(tmp: Path) -> None:
    print("\n[7] 失败的视频要排在队列最前面重试")
    db = tmp / "state7.db"
    st = StateStore(str(db))
    for i in range(3):
        st.upsert_video(f"disc{i}", status="discovered", title=f"disc{i}")
    for i in range(2):
        st.upsert_video(f"fail{i}", status="failed", title=f"fail{i}", error="boom")
    st.close()

    cfg = _iso_cfg(tmp)
    d = Daemon(cfg)
    d.state.close()          # 关掉 __init__ 里开的那个（否则临时目录删不掉）
    d.state = StateStore(str(db))
    order: list[str] = []

    class _FakePipe:
        def __init__(self, *a, **k):
            pass

        def section_has_room(self, rec):
            # 栏目配额：假的管线一律放行
            return True

        def process(self, vid, proxy=None, job_key=None, ignore_quota=False):
            order.append(vid)
            return True

    import yt2bili.pipeline as pl
    orig = pl.Pipeline
    pl.Pipeline = _FakePipe
    try:
        d.process_queue(proxy=None)
    finally:
        pl.Pipeline = orig

    check("两个失败的最先处理", set(order[:2]) == {"fail0", "fail1"}, str(order[:3]))
    check("总数没少", len(order) == 5, str(len(order)))
    st2 = StateStore(str(db))
    st2.close()
    d.state.close()


def test_reconcile_cleans_up(tmp: Path) -> None:
    print("\n[8] 对账补记后要清文件 + 补投稿记录（磁盘泄漏的根）")
    import json

    cfg = _iso_cfg(tmp)
    db = tmp / "state8.db"
    st = StateStore(str(db))
    wd = Path(cfg.workdir) / "vid1"
    wd.mkdir(parents=True, exist_ok=True)
    (wd / "vid1.mp4").write_bytes(b"x" * 4096)
    (wd / "subtitle.json").write_text("{}", encoding="utf-8")
    st.upsert_video("vid1", status="uploading", title="测试",
                    files={"video": str(wd / "vid1.mp4"),
                           "subtitle_json": str(wd / "subtitle.json")},
                    meta={"title": "测试"})
    st.close()

    d = Daemon(cfg)
    d.state.close()          # 关掉 __init__ 里开的那个
    d.state = StateStore(str(db))
    rec = d.state.get_video("vid1")
    d._cleanup_reconciled(rec, "BV1TESTRECON")

    check("大文件被删了（磁盘就是被这些吃掉的）",
          not (wd / "vid1.mp4").exists())
    check("字幕文件留着（等补传）", (wd / "subtitle.json").exists())

    mf = Path(cfg.get("cleanup.manifest"))
    recs = [json.loads(x) for x in mf.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("投稿记录补上了", any(r.get("video_id") == "vid1" for r in recs), str(recs))
    check("记了 bvid", any(r.get("bvid") == "BV1TESTRECON" for r in recs))
    check("标了是对账补记的", any(r.get("reconciled") for r in recs))

    n_before = len(recs)
    d._cleanup_reconciled(rec, "BV1TESTRECON")
    recs2 = [json.loads(x) for x in mf.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("重复对账不重复记录", len(recs2) == n_before, f"{n_before} -> {len(recs2)}")
    d.state.close()


def main() -> int:
    print("=== 启动恢复 / 防重复投稿 ===")
    with tempfile.TemporaryDirectory(prefix="yt2bili_recov_") as td:
        tmp = Path(td)
        test_recover_never_requeues_uploading(tmp)
        test_recover_resets_pre_upload_states(tmp)
        test_recover_reconciles_published(tmp)
        test_transcode_atomic(tmp)
        test_extract_audio_atomic(tmp)
        test_orphan_cleanup_exists(tmp)
        test_reconcile_cleans_up(tmp)
    with tempfile.TemporaryDirectory(prefix="yt2bili_recov2_") as td2:
        test_failed_retried_first(Path(td2))
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())


