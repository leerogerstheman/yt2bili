"""并发防护的单测：单实例锁 + 视频原子抢占。

背景：

* `Stop-ScheduledTask` 只杀 exe 那一层，真正干活的 python 是孙子进程，
  会活下来 -> 重启后变成两个守护进程抢同一个队列，轻则心跳互相覆盖，
  重则同一条视频被投两次。用操作系统文件锁保证单实例。

* 守护进程和 Web 控制台的「立即运行一轮」可能同时盯上同一条视频，
  两条流水线一起下载、一起投稿。用带条件的 UPDATE 原子抢占。

Usage: python scripts/test_concurrency.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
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


def make_daemon(tmp: Path) -> Daemon:
    cfg = Config(
        {"state": {"db": str(tmp / "s.db")},
         "workdir": str(tmp / "work"),
         "logdir": str(tmp / "logs"),
         "upload": {"enabled": False}},
        tmp / "config.yaml",
    )
    d = Daemon.__new__(Daemon)      # 不走 __init__，避免建库
    d.cfg = cfg
    d._lock_fh = None
    return d


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="yt2bili_lock_"))
    try:
        print("\n[1] 单实例锁")
        d1 = make_daemon(tmp)
        check("第一个实例能拿到锁", d1._acquire_lock() is True)

        d2 = make_daemon(tmp)
        check("第二个实例拿不到锁", d2._acquire_lock() is False)

        print("\n[2] 释放后可以再拿")
        d1._release_lock()
        d3 = make_daemon(tmp)
        check("释放后第三个实例能拿到锁", d3._acquire_lock() is True)
        d3._release_lock()

        print("\n[3] 进程退出锁自动释放（不留陈旧锁）")
        # 模拟「进程被硬杀」：不调用 _release_lock，只让对象失去引用
        d4 = make_daemon(tmp)
        check("拿到锁", d4._acquire_lock() is True)
        del d4
        import gc

        gc.collect()
        time.sleep(0.2)
        d5 = make_daemon(tmp)
        check("前一个实例没了之后能再拿", d5._acquire_lock() is True)
        d5._release_lock()

        print("\n[4] 视频原子抢占")
        st = StateStore(tmp / "s.db")
        st.upsert_video("vid000000001", status="discovered", title="测试")
        check("第一次抢到", st.claim_video("vid000000001", ["discovered"]) is True)
        check("第二次抢不到（别人在处理）",
              st.claim_video("vid000000001", ["discovered"]) is False)
        rec = st.get_video("vid000000001")
        check("状态已被改成 downloading", (rec.status if rec else "") == "downloading",
              f"status={rec.status if rec else '-'}")

        print("\n[5] 不在目标状态里的视频抢不到")
        st.upsert_video("vid000000002", status="uploaded", title="已投稿")
        check("uploaded 的抢不到", st.claim_video("vid000000002", ["discovered"]) is False)
        st.close()

        print("\n[6] 未知视频抢不到（不会凭空造一条）")
        st = StateStore(tmp / "s.db")
        check("不存在的视频抢不到",
              st.claim_video("不存在", ["discovered"]) is False)
        st.close()

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
