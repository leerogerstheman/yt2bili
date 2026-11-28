"""投稿节流 + 频控退避的单测。

背景：2026-10-23 实测撞到 B 站的 137022「投稿过于频繁」28 次、连续 36 分钟。
根因不是单纯投太快，而是**两个工作线程并行处理时，两条视频在同一分钟里
各投一条**。所以「最小间隔」必须在真正投稿那一刻生效，而且要全局串行。

这里测：
  · 两个线程同时投稿，第二次要等到间隔满足
  · 撞到 137022 时不再重试，直接抛 RateLimitError
  · 自适应惩罚：撞一次等更久，投成功了降一档
  · 惩罚状态落盘（重启后还记得刚撞过）
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import ratelimit, upload  # noqa: E402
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


def test_is_rate_limited() -> None:
    print("\n[1] 认得出 B 站的频控错误")
    err = Exception("接口返回错误代码：137022，信息：投稿过于频繁，请稍后再试。")
    check("137022 认得出来", upload.is_rate_limited(err) is True)
    check("中文描述也认得出来",
          upload.is_rate_limited(Exception("投稿过于频繁")) is True)
    check("406 也是频控（上传分片被 CDN 拒）",
          upload.is_rate_limited(Exception("网络错误，状态码：406 - Not Acceptable。")) is True)
    check("别的错误不算",
          upload.is_rate_limited(Exception("上传失败（重试 3 次）: 磁盘满")) is False)
    check("是 RateLimitError 的子类",
          issubclass(upload.RateLimitError, RuntimeError))


def test_penalty_backoff(tmp: Path) -> None:
    print("\n[2] 撞到频控 → 指数退避；投成功 → 降一档")
    pf = tmp / "penalty"
    ratelimit.set_penalty_file(pf)
    try:
        check("一开始没有惩罚", ratelimit.penalty_remaining() == 0)
        s1 = ratelimit.penalize()
        check("第一次撞要等 30 分钟", 1700 <= s1 <= 1900, f"{s1} 秒")
        check("进入惩罚期", ratelimit.penalty_remaining() > 0)
        s2 = ratelimit.penalize()
        check("第二次撞等更久（翻倍）", s2 >= s1 * 1.8, f"{s1} -> {s2}")
        s3 = ratelimit.penalize()
        check("第三次继续加", s3 >= s2 * 1.8, f"{s2} -> {s3}")

        ratelimit.relax()
        check("投成功后降一档", ratelimit.penalty_level() == 2,
              str(ratelimit.penalty_level()))

        print("\n[3] 惩罚要挡住投稿")
        ok, why = ratelimit.check(tmp / "none.jsonl")
        check("惩罚期内不能投", ok is False, why)
        check("说清楚是频控", "频控" in why, why)
    finally:
        ratelimit.set_penalty_file(None)
        ratelimit._PENALTY_UNTIL = 0.0
        ratelimit._PENALTY_LEVEL = 0


def test_penalty_persists(tmp: Path) -> None:
    print("\n[4] 惩罚状态落盘（守护进程重启后还记得）")
    pf = tmp / "penalty2"
    ratelimit.set_penalty_file(pf)
    try:
        ratelimit.penalize()
        check("落盘了", pf.exists())
        # 模拟重启：内存归零，重新读文件
        ratelimit._PENALTY_UNTIL = 0.0
        ratelimit._PENALTY_LEVEL = 0
        ratelimit.set_penalty_file(pf)
        check("重启后还在惩罚期", ratelimit.penalty_remaining() > 0,
              f"剩 {ratelimit.penalty_remaining()} 秒")
        check("档位也恢复了", ratelimit.penalty_level() >= 1,
              str(ratelimit.penalty_level()))
    finally:
        ratelimit.set_penalty_file(None)
        ratelimit._PENALTY_UNTIL = 0.0
        ratelimit._PENALTY_LEVEL = 0


def test_submit_lock_serializes(tmp: Path) -> None:
    print("\n[5] 投稿要全局串行 + 强制间隔")
    from yt2bili import pipeline as P

    # 5-1: 锁本身要真的互斥
    events: list[tuple[str, float]] = []
    ev_lock = threading.Lock()

    def _worker(tag: str):
        with P._SUBMIT_LOCK:
            with ev_lock:
                events.append(("in", tag))
            time.sleep(0.3)
            with ev_lock:
                events.append(("out", tag))

    ths = [threading.Thread(target=_worker, args=(f"t{i}",)) for i in range(2)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=30)
    first_out = next(i for i, e in enumerate(events) if e[0] == "out")
    second_in = max(i for i, e in enumerate(events) if e[0] == "in")
    check("两个线程没有同时进临界区", first_out < second_in,
          " ".join(f"{e[0]}:{e[1]}" for e in events))

    # 5-2: _do_upload 必须走这把锁
    import inspect
    src = inspect.getsource(P.Pipeline._do_upload)
    check("_do_upload 里用了投稿锁", "_SUBMIT_LOCK" in src)

    # 5-3: 间隔没到就得等
    cfg2 = Config.load(overrides={
        "upload.min_interval_minutes": 1,
        "upload.max_wait_minutes": 5,
        "cleanup.manifest": str(tmp / "m.jsonl"),
    })
    pipe = P.Pipeline.__new__(P.Pipeline)   # 不跑 __init__（避免开代理/模型）
    pipe.cfg = cfg2
    pipe._progress = P.progress.HUB
    P._LAST_SUBMIT_TS = time.time() - 58      # 58 秒前投过，间隔 60 秒 -> 还要等 2 秒
    t0 = time.time()
    try:
        pipe._wait_submit_slot()
    except upload.RateLimitError as e:
        check("等不到间隔会抛 RateLimitError", False, str(e))
    else:
        waited = time.time() - t0
        check("等到了间隔才放行", waited >= 1.0, f"等了 {waited:.1f} 秒")
    P._LAST_SUBMIT_TS = 0.0


def test_rate_limit_error_not_retried() -> None:
    print("\n[6] 撞到频控就不再重试（重试只会继续撞墙）")
    calls = {"n": 0}

    class _Uploader:
        def __init__(self, *a, **k):
            pass

        def add_event_listener(self, *a, **k):
            pass

        async def start(self):
            calls["n"] += 1
            raise Exception("接口返回错误代码：137022，信息：投稿过于频繁，请稍后再试。")

    import bilibili_api.video_uploader as vu
    orig = vu.VideoUploader
    vu.VideoUploader = _Uploader
    cfg = Config.load(overrides={"upload.credential_file": ""})

    class _Cred:
        sessdata = "s"
        bili_jct = "j"
        buvid3 = "b"
        dede_user_id = "1"
        access_token = ""
        refresh_token = ""
        expires_at = 0

    try:
        upload.upload_video("x.mp4", cred=_Cred(), title="t", desc="d",
                            tags=["a"], cfg=cfg, retries=3)
        check("抛出了 RateLimitError", False, "居然成功了")
    except upload.RateLimitError:
        check("抛出了 RateLimitError", True)
        check("只调了一次（没有白白重试 3 次）", calls["n"] == 1, str(calls["n"]))
    except Exception as e:
        check("抛出了 RateLimitError", False, f"{type(e).__name__}: {e}")
    finally:
        vu.VideoUploader = orig


def main() -> int:
    print("=== 投稿节流 / 频控退避 ===")
    with tempfile.TemporaryDirectory(prefix="yt2bili_throttle_") as td:
        tmp = Path(td)
        test_is_rate_limited()
        test_penalty_backoff(tmp)
        test_penalty_persists(tmp)
        test_submit_lock_serializes(tmp)
    test_rate_limit_error_not_retried()
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
