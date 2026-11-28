"""LLM 额度耗尽时的降级测试。

背景（2026-10-26）：MiniMax 的 Token Plan 用量打满，LLM 开始返回
`HTTP 429 已达到 Token Plan 用量上限`。老代码有两个问题：
  1. `mode=translate` 这条链路**没有本地兜底** → 整条字幕变成英文原文
  2. 压根没响应时**还在拆半重试** → 1 次失败被放大成 15 次失败，
     每次带 3 次重试 + 10/20 秒退避，一条视频白等好几分钟

Usage: python scripts\\test_llm_fallback.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import translator  # noqa: E402

OK = 0
FAIL = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {label}")
    else:
        FAIL += 1
        print(f"  ❌ {label}  {detail}")


class FakeLLM:
    """模拟一个完全不响应的 LLM（额度耗尽）。"""

    def __init__(self, mode: str = "none"):
        self.mode = mode
        self.calls = 0
        self.batch_lines = 15

    def _chat(self, messages):
        self.calls += 1
        if self.mode == "none":
            return None            # 429 耗尽 → None
        if self.mode == "garbage":
            return "这不是 JSON"
        return '["译文"]'


class FakeLocal:
    """假的本地 MarianMT：记下被翻译了哪些批次。"""

    def __init__(self):
        self.batches: list[list[str]] = []

    def translate(self, texts, on_progress=None):
        self.batches.append(list(texts))
        return ["本地译文:" + t for t in texts]


def test_no_response_falls_back() -> None:
    print("\n[1] LLM 完全不响应 → 整批交给本地 MarianMT，不拆半")
    llm = FakeLLM("none")
    local = FakeLocal()
    tr = translator.LLMTranslator(llm, 15, fallback=local)
    out = tr.translate([f"line{i}" for i in range(15)])
    check("只调了 1 次 LLM（没拆半）", llm.calls == 1, f"调了 {llm.calls} 次")
    check("本地翻译器被调用了", len(local.batches) == 1, f"{len(local.batches)} 批")
    check("每条都拿到中文译文", len(out) == 15 and all(o.startswith("本地译文") for o in out),
          str(out[:2]))
    check("没有英文原文残留", not any(o.startswith("line") for o in out))


def test_circuit_breaker() -> None:
    print("\n[2] 连续失败 → 熔断，不再发请求")
    llm = FakeLLM("none")
    local = FakeLocal()
    tr = translator.LLMTranslator(llm, 15, fallback=local)
    tr._max_fail_streak = 3
    for _ in range(5):
        tr.translate([f"line{i}" for i in range(15)])
    check("熔断后不再调 LLM", llm.calls == 3, f"调了 {llm.calls} 次")
    check("每批都走了本地翻译", len(local.batches) == 5, f"{len(local.batches)} 批")

    print("  —— 冷却 30 分钟后允许再试一次 ——")
    tr._retry_at = 0.0
    before = llm.calls
    tr.translate(["x"])
    check("冷却结束会再试 LLM 一次", llm.calls == before + 1, f"{llm.calls - before}")


def test_garbage_still_splits() -> None:
    print("\n[3] 有响应但格式不对 → 仍然拆半重试（这是合理的）")
    llm = FakeLLM("garbage")
    local = FakeLocal()
    tr = translator.LLMTranslator(llm, 15, fallback=local)
    tr.translate([f"line{i}" for i in range(4)])
    check("格式不对会多调几次", llm.calls > 1, f"调了 {llm.calls} 次")


def test_no_fallback_keeps_original() -> None:
    print("\n[4] 没有本地兜底时：保留英文原文，不崩")
    llm = FakeLLM("none")
    tr = translator.LLMTranslator(llm, 15, fallback=None)
    out = tr.translate(["hello", "world"])
    check("返回原样", out == ["hello", "world"], str(out))
    check("不抛异常", True)


def main() -> int:
    print("=== LLM 额度耗尽的降级 ===")
    test_no_response_falls_back()
    test_circuit_breaker()
    test_garbage_still_splits()
    test_no_fallback_keeps_original()
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
