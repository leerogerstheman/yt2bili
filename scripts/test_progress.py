"""进度中枢（ProgressHub）的单测。

重点是**死锁**那一条：
`update()` 在持有锁的情况下调用 `start()`，而 `start()` 又要拿同一把锁。
普通 `threading.Lock` 不可重入 -> 死锁。

这个 bug 真实发生过：守护进程在处理**第一条**视频时卡死不动
（队列为空时循环进不去，所以之前一直没暴露）。

Usage: python scripts/test_progress.py
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.progress import (  # noqa: E402
    STAGE_LABELS,
    STAGE_ORDER,
    STAGE_WEIGHTS,
    ProgressHub,
)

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
    print("\n[1] 死锁回归：给一个不存在的 key 调 update")
    hub = ProgressHub()
    finished = []

    def worker():
        hub.update("run", "等待", title="测试")
        finished.append(1)

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    th.join(timeout=5)
    check("update 新 key 不会卡死", not th.is_alive(),
          "线程仍在运行 —— 死锁了！")
    check("update 真的执行完了", len(finished) == 1)
    check("记录建出来了", hub.get("run") is not None)

    print("\n[2] 多线程并发 update 同一个新 key")
    hub2 = ProgressHub()
    errors: list[str] = []

    def w2(i: int):
        try:
            for _ in range(50):
                hub2.update("run", "下载", detail=str(i))
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))

    ths = [threading.Thread(target=w2, args=(i,), daemon=True) for i in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=15)
    check("并发 update 全部结束", not any(t.is_alive() for t in ths))
    check("并发 update 无异常", not errors, str(errors[:2]))

    print("\n[3] start / update / finish / clear 基本行为")
    hub3 = ProgressHub()
    hub3.start("k1", title="标题", total=3)
    it = hub3.get("k1")
    check("start 建好了记录", it is not None)
    check("标题正确", it["title"] == "标题")
    check("总数正确", it["total"] == 3)
    check("初始阶段是等待", it["stage"] == "等待")

    hub3.update("k1", "转写", detail="转写中…")
    it = hub3.get("k1")
    check("阶段更新了", it["stage"] == "转写")
    check("阶段标签有中文", it["stage_label"] == STAGE_LABELS["转写"])
    check("详情更新了", it["detail"] == "转写中…")
    check("百分比 > 0", it["percent"] > 0)

    hub3.update("k1", "转写", done=1, total=2)
    it = hub3.get("k1")
    check("阶段内进度算出更高百分比",
          it["percent"] > ProgressHub()._new_item("x")["percent"] + 1)

    hub3.finish("k1", "done", "完成")
    it = hub3.get("k1")
    check("finish 后状态是 done", it["state"] == "done")
    check("finish 后百分比 100", it["percent"] == 100.0)

    hub3.clear("k1")
    check("clear 删掉了", hub3.get("k1") is None)

    print("\n[4] 阶段权重")
    check("权重加起来是 1", abs(sum(STAGE_WEIGHTS.values()) - 1.0) < 1e-6,
          str(sum(STAGE_WEIGHTS.values())))
    check("每个阶段都有权重", all(s in STAGE_WEIGHTS for s in STAGE_ORDER))
    check("每个阶段都有中文标签", all(s in STAGE_LABELS for s in STAGE_ORDER))
    check("阶段链包含关键环节",
          all(s in STAGE_ORDER for s in ("下载", "转写", "翻译", "投稿", "字幕", "合集", "清理")))

    print("\n[5] 百分比是递增的")
    hub5 = ProgressHub()
    pcts = []
    for stage in STAGE_ORDER:
        hub5.update("k", stage)
        pcts.append(hub5.get("k")["percent"])
    check("按阶段链递增", all(pcts[i] <= pcts[i + 1] for i in range(len(pcts) - 1)),
          str(pcts))

    print("\n[6] snapshot 只清理「已结束」的条目，运行中的保留")
    hub6 = ProgressHub()
    for i in range(30):
        hub6.start(f"k{i}")
        hub6.finish(f"k{i}", "done")
    check("已结束的条目被清掉了", len(hub6.snapshot()) <= ProgressHub.MAX_ITEMS,
          str(len(hub6.snapshot())))

    hub7 = ProgressHub()
    for i in range(30):
        hub7.start(f"r{i}")          # 都是 running
    check("运行中的不会被误删", len(hub7.snapshot()) == 30,
          str(len(hub7.snapshot())))

    print(f"\n结果：{OK} 通过 / {FAIL} 失败\n")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
