"""并行处理与状态库线程安全的单测。

覆盖：
  · 多线程下队列里的每条视频只被处理一次
  · 真的并行（同时处理数 > 1），不是串行
  · StateStore 多线程读写不出错（SQLite 跨线程）
  · 视频的原子抢占：两个进程/线程抢同一条，只有一个抢到

Usage: python scripts/test_parallel.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="yt2bili_par_"))
    try:
        cfg = Config(
            {
                "state": {"db": str(tmp / "s.db")},
                "workdir": str(tmp / "work"),
                "logdir": str(tmp / "logs"),
                "upload": {"enabled": False},
                "daemon": {"workers": 3},
            },
            tmp / "config.yaml",
        )

        print("\n[1] StateStore 多线程读写")
        st = StateStore(cfg.db_path)
        errors: list[str] = []

        def w(i: int):
            try:
                for j in range(20):
                    st.upsert_video(f"v{i}_{j}", status="discovered", title=f"t{i}_{j}")
                    st.get_video(f"v{i}_{j}")
                    st.list_videos(["discovered"])
            except Exception as e:  # noqa: BLE001
                errors.append(f"{type(e).__name__}: {e}")

        ths = [threading.Thread(target=w, args=(i,), daemon=True) for i in range(6)]
        for t in ths:
            t.start()
        for t in ths:
            t.join(timeout=30)
        check("多线程读写无异常", not errors, str(errors[:2]))
        check("都写进去了", len(st.list_videos(["discovered"])) == 120,
              str(len(st.list_videos(["discovered"]))))
        st.close()

        print("\n[2] 原子抢占：同一条视频只能被抢到一次")
        st2 = StateStore(cfg.db_path)
        st2.upsert_video("clash", status="discovered", title="抢")
        got: list[bool] = []
        lock = threading.Lock()

        def claim():
            r = st2.claim_video("clash", ["discovered"])
            with lock:
                got.append(r)

        ths = [threading.Thread(target=claim, daemon=True) for _ in range(5)]
        for t in ths:
            t.start()
        for t in ths:
            t.join(timeout=10)
        check("有且只有一个抢到", got.count(True) == 1, str(got))
        st2.close()

        print("\n[3] 守护进程并行处理")
        import yt2bili.pipeline as pipe_mod

        # 换个干净的库，别把上一段留下的 120 条也算进来
        cfg2 = Config(
            {
                "state": {"db": str(tmp / "s2.db")},
                "workdir": str(tmp / "work2"),
                "logdir": str(tmp / "logs2"),
                "upload": {"enabled": False},
                "daemon": {"workers": 3},
            },
            tmp / "config2.yaml",
        )
        st3 = StateStore(cfg2.db_path)
        for i in range(4):
            st3.upsert_video(f"p{i}", status="discovered", title=f"视频{i}",
                              url=f"https://x/{i}")
        st3.close()

        processed: list[str] = []
        cur = {"n": 0}
        maxcur = {"n": 0}
        plock = threading.Lock()

        class FakePipeline:
            def __init__(self, cfg_, state_):
                self.cfg = cfg_
                self.state = state_

            def section_has_room(self, rec):
                # 栏目配额：假的管线一律放行
                return True

            def process(self, video_id, proxy=None, resub=False, job_key=None,
                        force=False, ignore_quota=False):
                with plock:
                    cur["n"] += 1
                    maxcur["n"] = max(maxcur["n"], cur["n"])
                time.sleep(0.6)          # 假装在干活
                with plock:
                    processed.append(video_id)
                    cur["n"] -= 1
                return True

        orig = pipe_mod.Pipeline
        pipe_mod.Pipeline = FakePipeline
        try:
            d = Daemon(cfg2, interval=1, workers=3)
            d.state = StateStore(cfg2.db_path)
            ok, bad = d.process_queue(None)
            d.state.close()
        finally:
            pipe_mod.Pipeline = orig

        check("全部处理完了", ok == 4 and bad == 0, f"ok={ok} bad={bad}")
        check("每条只处理一次", len(processed) == len(set(processed)) == 4, str(processed))
        check("确实是并行的", maxcur["n"] > 1, f"同时最多 {maxcur['n']} 条")

        print("\n[4] 单线程时保持串行")
        cfg3 = Config(
            {
                "state": {"db": str(tmp / "s3.db")},
                "workdir": str(tmp / "work3"),
                "logdir": str(tmp / "logs3"),
                "upload": {"enabled": False},
            },
            tmp / "config3.yaml",
        )
        st4 = StateStore(cfg3.db_path)
        for i in range(3):
            st4.upsert_video(f"s{i}", status="discovered", title=f"s{i}")
        st4.close()
        processed.clear()
        maxcur["n"] = 0
        pipe_mod.Pipeline = FakePipeline
        try:
            d = Daemon(cfg3, interval=1, workers=1)
            d.state = StateStore(cfg3.db_path)
            d.process_queue(None)
            d.state.close()
        finally:
            pipe_mod.Pipeline = orig
        check("单线程时同时只有 1 条", maxcur["n"] == 1, f"同时最多 {maxcur['n']} 条")
        check("串行也全部处理完了", len(processed) == 3, str(len(processed)))

        print("\n[5] 限时运行参数")
        d = Daemon(cfg, interval=1, workers=4, max_hours=2.5)
        check("workers 读到了", d.workers == 4, str(d.workers))
        check("max_hours 读到了", d.max_hours == 2.5, str(d.max_hours))
        d = Daemon(cfg, interval=1, workers=0)
        check("workers=0 时退回 1", d.workers == 1, str(d.workers))

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
