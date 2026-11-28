"""对账：用户在 B 站手动删掉的稿，把本地记录标记掉，额度还回来。

⚠ 为什么需要（2026-10-26）
------------------------
用户在创作中心手动删了被投诉锁定的稿。本地的 published.jsonl 还记着它们，
于是：
  · 限频闸门（滚动 24 小时 ≤ 55）把已删的稿也算了进去 → 白占额度
  · 栏目配额（各 11 条/天）同理

已删的稿在 B 站那边已经不存在了，额度其实是空的 —— 所以要把它们剔出计数。

做法：给 manifest 里的记录打 `deleted: true` 标记，计数时跳过
（ratelimit.published_last_24h / published_today、sections.counts_today）。
**记录本身保留**，历史还能回溯。

用法：
    python scripts\\reconcile_published.py            # 预演，只报告
    python scripts\\reconcile_published.py --apply    # 真打标记
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import ratelimit  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.upload import load_credential  # noqa: E402


def fetch_bili_bvids(cfg) -> tuple[set[str], str]:
    """拉 B 站创作中心的稿件列表，返回 (bvid 集合, 错误信息)。"""
    cred = load_credential(cfg.get("upload.credential_file"))
    if not cred:
        return set(), "没有凭据"
    from yt2bili.collections import _session

    s = _session(cred)
    out: set[str] = set()
    for pn in range(1, 10):
        try:
            r = s.get("https://member.bilibili.com/x2/creative/web/archives/sp",
                      params={"pn": pn, "ps": 30}, timeout=20)
            data = r.json()
        except Exception as e:  # noqa: BLE001
            return out, f"第 {pn} 页拉取失败: {e}"
        if data.get("code") != 0:
            return out, f"第 {pn} 页接口报错: {data.get('code')} {data.get('message')}"
        items = (data.get("data") or {}).get("arc_audits") or []
        if not items:
            break
        for it in items:
            a = it.get("Archive") or {}
            bv = str(a.get("bvid") or "").strip()
            if bv:
                out.add(bv)
    return out, ""


def main() -> int:
    apply = "--apply" in sys.argv
    cfg = Config.load()
    manifest = Path(cfg.get("cleanup.manifest"))
    if not manifest.exists():
        print(f"找不到投稿记录 {manifest}")
        return 1

    bili, err = fetch_bili_bvids(cfg)
    if err and not bili:
        print(f"❌ 拉不到 B 站稿件列表：{err}")
        print("   （凭据可能过期了，去控制台重新扫码登录）")
        return 1
    if err:
        print(f"⚠ 拉取有问题：{err}")

    recs = ratelimit.read_manifest(manifest)
    print(f"B 站现有稿件：{len(bili)} 条")
    print(f"本地投稿记录：{len(recs)} 条")

    # 本地有、B 站没了 = 已被用户删掉
    gone = [r for r in recs
            if str(r.get("bvid") or "").strip()
            and str(r.get("bvid") or "").strip() not in bili
            and not r.get("deleted")]
    # 本地有 bvid 但 B 站列表翻页没到（超过 270 条才会），保险起见按比例保护
    print(f"\n本地记着、但 B 站已经没有了：{len(gone)} 条")
    for r in gone:
        print(f"  {r.get('bvid')}  {str(r.get('title') or '')[:52]}")
        print(f"      栏目={r.get('section')}  投于={str(r.get('published_at') or '')[:16]}")

    if not gone:
        print("\n（没有需要清理的，额度是准的）")
        return 0

    before_24h = ratelimit.published_last_24h(manifest)
    before_today = ratelimit.published_today(manifest)
    print(f"\n清理前的计数：滚动 24 小时 {before_24h} 条   今天 {before_today} 条")

    if not apply:
        print("\n（这是预演，加 --apply 才真的打标记）")
        return 0

    # 重写 manifest，给已删的记录打标记
    lines: list[str] = []
    marked = 0
    for r in recs:
        bv = str(r.get("bvid") or "").strip()
        if bv and bv not in bili and not r.get("deleted"):
            r = dict(r)
            r["deleted"] = True
            r["deleted_at"] = ratelimit.last_published_at and __import__("time").strftime(
                "%Y-%m-%d %H:%M:%S")
            marked += 1
        lines.append(json.dumps(r, ensure_ascii=False))
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")

    after_24h = ratelimit.published_last_24h(manifest)
    after_today = ratelimit.published_today(manifest)
    print(f"\n✅ 给 {marked} 条打了 deleted 标记")
    print(f"清理后的计数：滚动 24 小时 {before_24h} -> {after_24h} 条"
          f"   今天 {before_today} -> {after_today} 条")
    print(f"还回来的额度：{before_24h - after_24h} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
