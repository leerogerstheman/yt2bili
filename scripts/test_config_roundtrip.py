"""实测 Web 控制台的配置保存：改一个值 → PUT → 看 config.yaml 真变了吗、注释还在吗。

用法：python scripts\test_config_roundtrip.py
"""
from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.config import Config  # noqa: E402

BASE = "http://127.0.0.1:8765"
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


def api(path: str, method: str = "GET", payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, method=method, data=data,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def comment_lines(p: Path) -> int:
    return sum(1 for ln in p.read_text(encoding="utf-8").splitlines()
               if ln.strip().startswith("#"))


def main() -> int:
    cfg_path = Path(Config.load().path)
    before_text = cfg_path.read_text(encoding="utf-8")
    before_comments = comment_lines(cfg_path)
    before_lines = len(before_text.splitlines())
    # 记住原值，测完要还原（不能记「改到一半」的值）
    orig_no_reprint = Config.load().get("upload.no_reprint")

    print("=== 1) 读取接口 ===")
    got = api("/api/config")
    check("/api/config 返回结构完整", isinstance(got, dict) and "upload" in got)
    check("含栏目配置", "sections" in got and len(got.get("sections", {}).get("rules", [])) == 4,
          str(len(got.get("sections", {}).get("rules", []))))
    check("含代理配置", "proxy" in got)
    check("含 LLM 配置", "localize" in got and "llm" in got["localize"])
    key = got.get("localize", {}).get("llm", {}).get("api_key", "")
    # 用户 2026-10-25 明确选择「保持明文回传，编辑方便」，
    # 所以这里断言 key **确实**在（但不打印内容，避免泄进日志）。
    check("api_key 按用户选择明文回传（不打印内容）",
          bool(key) and key.startswith("sk-"), f"长度 {len(key)}")

    print("\n=== 2) 保存往返（改一个 UI 上有的项）===")
    old = got["metadata"]["tag_count"]
    new = 9 if old != 9 else 7
    payload = {"metadata": {"tag_count": new}}
    api("/api/config", "PUT", payload)

    after = Config.load()
    check("磁盘上的值真的变了", after.get("metadata.tag_count") == new,
          f"{old} -> {after.get('metadata.tag_count')}")
    check("重新读接口也是新值",
          api("/api/config")["metadata"]["tag_count"] == new)

    print("\n=== 3) 注释和格式有没有被冲掉 ===")
    after_text = cfg_path.read_text(encoding="utf-8")
    after_comments = comment_lines(cfg_path)
    check("注释行数没减少", after_comments >= before_comments,
          f"{before_comments} -> {after_comments}")
    check("总行数没大幅缩水", len(after_text.splitlines()) >= before_lines - 2,
          f"{before_lines} -> {len(after_text.splitlines())}")
    for key in ("滚动 24 小时", "B 站滚动 24 小时", "⚠️"):
        check(f"关键注释还在：{key}", key in after_text)

    print("\n=== 4) 改回去 ===")
    api("/api/config", "PUT", {"metadata": {"tag_count": old}})
    check("恢复原值", Config.load().get("metadata.tag_count") == old,
          str(Config.load().get("metadata.tag_count")))

    print("\n=== 5) 栏目能不能从面板改（模拟新前端只提交被覆盖的键）===")
    rules = api("/api/config")["sections"]["rules"]
    lim = rules[0]["daily_limit"]
    new_rules = [dict(r) for r in rules]
    new_rules[0]["daily_limit"] = lim + 1
    new_rules[0]["exclude_channels"] = list(new_rules[0].get("exclude_channels") or []) + ["测试频道"]
    api("/api/config", "PUT", {"sections": {"rules": new_rules}})
    after_cfg = Config.load()
    got_rules = after_cfg.get("sections.rules")
    check("栏目配额真的改了", got_rules[0]["daily_limit"] == lim + 1,
          str(got_rules[0]["daily_limit"]))
    check("排除的官方频道真的改了", "测试频道" in (got_rules[0].get("exclude_channels") or []),
          str(got_rules[0].get("exclude_channels")))
    check("栏目数量没变", len(got_rules) == len(rules), str(len(got_rules)))
    # 改回去
    api("/api/config", "PUT", {"sections": {"rules": rules}})
    check("栏目配额改回去了", Config.load().get("sections.rules")[0]["daily_limit"] == lim)

    print("\n=== 6) 面板保存不会覆盖用户手改的其它配置 ===")
    # 模拟「用户直接改了 config.yaml」：把一个面板上没有的键改掉
    # （幂等：不管现在是 0 还是 1，都能识别出来）
    raw = cfg_path.read_text(encoding="utf-8")
    import re
    m = re.search(r"^(\s*)no_reprint:\s*\d+", raw, re.M)
    if m:
        cfg_path.write_text(raw[:m.start()] + m.group(1) + "no_reprint: 1"
                            + raw[m.end():], encoding="utf-8")
        check("手改的标记写进去了", Config.load().get("upload.no_reprint") == 1)
        # 面板此时保存的是「只含表单覆盖的键」的 payload
        api("/api/config", "PUT", {"metadata": {"tag_count": 6}})
        check("面板保存后，手改的 upload.no_reprint 没被盖回去",
              Config.load().get("upload.no_reprint") == 1,
              str(Config.load().get("upload.no_reprint")))
        api("/api/config", "PUT", {"metadata": {"tag_count": 8}})
        check("恢复 tag_count", Config.load().get("metadata.tag_count") == 8)
        # 恢复原值（用最初记下的那个，不是「改到一半」的）
        cfg_path.write_text(raw, encoding="utf-8")
        api("/api/config", "PUT", {"metadata": {"tag_count": 8}})
        cfg_path.write_text(
            re.sub(r"^(\s*)no_reprint:\s*\d+",
                   lambda mm: mm.group(1) + f"no_reprint: {orig_no_reprint}",
                   cfg_path.read_text(encoding="utf-8"), flags=re.M),
            encoding="utf-8")
        check("no_reprint 恢复原值",
              Config.load().get("upload.no_reprint") == orig_no_reprint,
              str(Config.load().get("upload.no_reprint")))
    else:
        check("找到 no_reprint 标记（跳过该项）", False, "配置里没有这个键")

    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
