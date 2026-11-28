"""全量回归：把 scripts/ 下所有离线单测跑一遍，汇总结果。

用法：python scripts\run_regression.py
退出码 0 = 全绿。
"""
from __future__ import annotations

import io
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

# 这些依赖真实网络/凭据，不进回归
SKIP = {"run_regression.py", "test_localize.py", "test_keyword_source.py"}

TESTS = [
    "test_opt.py",
    "verify_upload_opts.py",
    "test_webui.mjs",          # 前端逻辑（node）
    "test_run_cmd.py",         # 子进程超时/进程树
    "test_active_hours.py",    # 运作时段 / 一键全停
    "test_lang_filter.py",     # 语言白名单（只搬英文/日文）
    "test_official.py",        # 官方频道 / 官方物料排除（版权投诉防护）
    "test_metaslim.py",        # 元数据瘦身（别把 info.json 整个存进状态库）
    "test_llm_fallback.py",    # LLM 额度耗尽 → 本地 MarianMT 兜底 + 熔断
    "test_filters.py",
    "test_metainfo.py",
    "test_intent.py",
    "test_collections.py",
    "test_progress.py",
    "test_parallel.py",
    "test_subtitle_clamp.py",
    "test_dedup.py",
    "test_recover.py",
    "test_pause.py",
    "test_notify.py",
    "test_ratelimit.py",
    "test_throttle.py",
    "test_cleanup.py",
    "test_upload_retry.py",
    "test_stop_marker.py",
    "test_concurrency.py",
    "test_sections.py",
    "test_plan.py",            # 每日名单（04:00 定 45 条，不结转）
]


def main() -> int:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT)

    failed: list[str] = []
    total_ok = 0
    for name in TESTS:
        path = ROOT / "scripts" / name
        if not path.exists():
            print(f"  ?? {name} 不存在，跳过")
            continue
        t0 = time.time()
        cmd = [str(PY), str(path)]
        if path.suffix == ".mjs":
            cmd = ["node", str(path)]
        try:
            p = subprocess.run(
                cmd,
                cwd=str(ROOT), env=env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=300,
            )
        except subprocess.TimeoutExpired:
            print(f"  TIMEOUT {name}")
            failed.append(name)
            continue
        dt = time.time() - t0
        out = (p.stdout or "") + (p.stderr or "")
        ok = 0
        bad = 0
        for line in out.splitlines():
            s = line.strip()
            if s.startswith("✅"):
                ok += 1
            elif s.startswith("❌"):
                bad += 1
        total_ok += ok
        status = "OK " if p.returncode == 0 else "FAIL"
        print(f"  {status} {name:<26} {ok:>4} 通过 {bad:>3} 失败  {dt:.1f}s")
        if p.returncode != 0:
            failed.append(name)
            for line in out.splitlines():
                s = line.strip()
                if s.startswith("❌") or "Error" in s or "Traceback" in s:
                    print(f"       | {s}")

    print(f"\n合计 {total_ok} 断言通过；失败文件 {len(failed)}")
    if failed:
        print("失败：" + ", ".join(failed))
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
