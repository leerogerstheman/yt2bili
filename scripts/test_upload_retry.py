"""上传重试机制的桩测试（不真的投稿）。

把 VideoUploader.start 打桩，验证：
  1. 失败会重试
  2. 重试到上限后抛出
  3. 第 N 次成功就返回，不多试
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import upload  # noqa: E402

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


def main() -> int:
    print("上传重试桩测试")
    print("=" * 60)

    import bilibili_api.video_uploader as vu

    calls = {"n": 0}

    def make_stub(fail_times: int):
        async def fake_start(self):
            calls["n"] += 1
            if calls["n"] <= fail_times:
                raise RuntimeError(f"模拟第 {calls['n']} 次失败")
            return {"bvid": "BV1TEST", "aid": 1}
        return fake_start

    cred = upload.Credential(sessdata="x", bili_jct="y", buvid3="z", dede_user_id="1")
    cfg = {"upload": {"tid": 21, "copyright": 2, "source": "s", "tags": ["t"]}}
    video = Path(r"F:\yt2bili\tests\fixtures\zoo.mp4")
    if not video.exists():
        import subprocess
        import sys as _sys

        d = Path(r"F:\yt2bili\tests\fixtures")
        d.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [_sys.executable, "-m", "yt_dlp", "--proxy", "http://127.0.0.1:7890",
             "--no-warnings", "-f", "bv*+ba/b", "--ffmpeg-location", r"D:\ffmpeg\bin",
             "--merge-output-format", "mp4",
             "-o", str(d / "zoo.%(ext)s"),
             "https://www.youtube.com/watch?v=jNQXAC9IVRw"],
            capture_output=True, timeout=300,
        )
    if not video.exists():
        print("  (跳过：没有测试视频)")
        return 0

    orig = vu.VideoUploader.start

    # 1) 前两次失败，第三次成功
    calls["n"] = 0
    vu.VideoUploader.start = make_stub(2)
    t0 = time.time()
    try:
        res = upload.upload_video(video, cred=cred, title="测试", desc="d",
                                  tags=["t"], cfg=cfg, retries=3)
        check("重试后成功", res.get("bvid") == "BV1TEST", f"调用 {calls['n']} 次")
        check("成功时不多试", calls["n"] == 3, f"实际 {calls['n']} 次")
        check("有退避等待", time.time() - t0 >= 5, f"耗时 {time.time()-t0:.1f}s")
    except Exception as e:  # noqa: BLE001
        check("重试后成功", False, str(e))

    # 2) 一直失败 -> 到上限抛出
    calls["n"] = 0
    vu.VideoUploader.start = make_stub(99)
    try:
        upload.upload_video(video, cred=cred, title="测试", desc="d",
                            tags=["t"], cfg=cfg, retries=2)
        check("一直失败时抛错", False, "居然成功了")
    except RuntimeError as e:
        check("一直失败时抛错", "重试 2 次" in str(e), str(e)[:60])
        check("尝试次数等于上限", calls["n"] == 2, f"实际 {calls['n']} 次")

    vu.VideoUploader.start = orig

    print("\n=== 标题进 meta 的清洗 ===")
    meta = upload._build_meta(cfg, "  #标题#   测试  ", "desc", ["a", "b"])
    print(f"    {meta['title']!r}")
    check("meta 里的标题已清洗", meta["title"] == "标题 测试", repr(meta["title"]))
    check("meta 标题不超 80", len(meta["title"]) <= 80)

    print("\n=== aiohttp 会话要关干净（不能留 Unclosed 报错） ===")
    import gc
    import warnings

    import bilibili_api.utils.network as bn

    def _pool() -> dict:
        p = getattr(bn, "__session_pool", None)
        return p if isinstance(p, dict) else {}

    async def _touch_session():
        bn.get_session()
        return len(_pool())

    upload._run(_touch_session())
    check("会话池已清空（loop 关之前就关了会话）",
          len(_pool()) == 0, f"剩 {len(_pool())} 个")

    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        gc.collect()
    unclosed = [str(x.message) for x in w if "Unclosed" in str(x.message)]
    check("没有 Unclosed 警告", not unclosed, str(unclosed[:2]))

    print("\n=== 不能去关别的线程正在用的会话 ===")
    # 实测踩过的坑：两个工作线程并发上传时，A 的收尾去扫全量会话，
    # 把 B 正在用的会话也关了 -> B 的 loop 正在跑，抛
    # "This event loop is already running" -> B 的会话最后只能被 GC
    # 回收，aiohttp 打一堆 Unclosed 报错。
    import asyncio
    import threading

    import aiohttp

    holder: dict = {}
    ready = threading.Event()
    stop = threading.Event()

    def _worker():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _make():
            s = aiohttp.ClientSession()
            holder["sess"] = s
            holder["loop"] = loop
            ready.set()
            while not stop.is_set():
                await asyncio.sleep(0.05)
            await s.close()

        try:
            loop.run_until_complete(_make())
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    ready.wait(15)
    sess = holder.get("sess")
    check("别的线程的会话建起来了", sess is not None)
    if sess is not None:
        # 把日志换成假的，专门盯那条 RuntimeError ——
        # 旧代码会在这里炸 "This event loop is already running"，
        # 会话虽然没被关掉（所以 closed 检查抓不到），但已经被打扰过了，
        # 它的主人线程随后就管不住这个会话了。
        recorded: list[str] = []

        class _FakeLog:
            def warning(self, msg, *a, **k):
                recorded.append(str(msg) % a if a else str(msg))

            def info(self, *a, **k):
                pass

            def debug(self, *a, **k):
                pass

            def error(self, *a, **k):
                pass

        orig_log = upload.log
        upload.log = _FakeLog()
        try:
            n = upload._close_leftover_sessions()
        finally:
            upload.log = orig_log
        check("没去关正在跑的会话", not sess.closed, f"closed={sess.closed}")
        check("兜底关闭数为 0", n == 0, str(n))
        check("没报「event loop is already running」",
              not any("already running" in r for r in recorded), str(recorded[:2]))
    stop.set()
    th.join(timeout=15)

    print("\n" + "=" * 60)
    print(f"通过 {OK} 项，失败 {FAIL} 项")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
