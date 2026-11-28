"""把已投稿的稿件补进/换到正确的合集。

用法：
    python _recollect_apply.py --dry                 # 只报告
    python _recollect_apply.py --apply --bvid BV...  # 只处理一条
    python _recollect_apply.py --apply --limit 20    # 批量（限速 3 秒/条）

判定依据：state.db 的 meta（标题/智能标签/栏目）→ 新规则 → 目标合集；
再调 B 站接口查这条稿件**当前**在哪个合集，已经在目标里的直接跳过。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, r"F:\yt2bili")
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from yt2bili import collections, config as cfg_mod, upload  # noqa: E402
from yt2bili.log import get as _get_log  # noqa: E402

log = _get_log()

RENAME = {
    "炉石": "暴雪相关",
    "守望先锋": "暴雪相关",
    "原神与二次元游戏": "二次元游戏相关",
    "星穹铁道": "二次元游戏相关",
    "二次元动漫": "动漫相关",
    "拼装模型": "高达与拼装模型",
    "热点": "",
}

AUDIT = Path(r"F:\yt2bili\logs\collection_backfill.jsonl")


def load_rows():
    rows = [json.loads(l) for l in open(r"F:\yt2bili\published.jsonl", encoding="utf-8") if l.strip()]
    # 同一 bvid 可能有多条记录（重复投稿），只保留最后一条
    by_bvid = {}
    for r in rows:
        if r.get("bvid"):
            by_bvid[r["bvid"]] = r
    return list(by_bvid.values())


def load_meta():
    con = sqlite3.connect(r"file:F:\yt2bili\state.db?mode=ro", uri=True)
    out = {}
    for vid, m in con.execute("select video_id, meta from videos"):
        try:
            out[vid] = json.loads(m) if m else {}
        except Exception:
            out[vid] = {}
    return out


def done_set():
    s = set()
    if AUDIT.exists():
        for line in AUDIT.read_text(encoding="utf-8").splitlines():
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("status") in ("added", "already", "skipped"):
                s.add(o.get("bvid"))
    return s


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--bvid", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sleep", type=float, default=3.0)
    args = ap.parse_args()

    cfg = cfg_mod.Config.load(r"F:\yt2bili\config.yaml")
    router = collections.CollectionRouter(cfg)
    cred = upload.load_credential(cfg.get("upload.credential_file"))
    if not cred:
        print("没有凭据")
        return 1

    met = load_meta()
    rows = load_rows()
    done = done_set()

    targets = []
    for r in rows:
        bvid = r["bvid"]
        m = met.get(r.get("video_id") or "") or {}
        title = m.get("title_zh") or m.get("title") or r.get("title") or ""
        target = router.route(
            title, tags=m.get("smart_tags") or [],
            desc=str(m.get("description") or ""),
            source=str(m.get("discovered_by") or ""),
            section=str(m.get("section") or ""),
        )
        cur = RENAME.get(r.get("collection") or "", r.get("collection") or "")
        if not target or not r.get("aid"):
            continue
        # 只处理「有栏目」的稿件：栏目是人工策展的，归类可信；没有栏目的
        # （早期热点/关键词源、手动链接）不该硬塞进某个合集。
        if not str(m.get("section") or "").strip():
            continue
        if cur == target:
            continue
        if bvid in done:
            continue
        targets.append({"bvid": bvid, "aid": int(r["aid"]), "target": target,
                        "title": title, "was": cur or "(未归档)",
                        "published_at": r.get("published_at", "")})

    if args.bvid:
        targets = [t for t in targets if t["bvid"] == args.bvid]
    if args.limit:
        targets = targets[: args.limit]

    print(f"待处理 {len(targets)} 条；模式={'APPLY' if args.apply else 'DRY'}")
    if not args.apply:
        for t in targets[:20]:
            print(f"  {t['bvid']} {t['was']} → {t['target']}  {t['title'][:36]}")
        if len(targets) > 20:
            print(f"  … 其余 {len(targets)-20} 条")
        return 0

    seasons = {c["title"]: c for c in collections.list_collections(cred)}
    ok = fail = skip = 0
    for i, t in enumerate(targets, 1):
        season = seasons.get(t["target"])
        if not season:
            print(f"[{i}/{len(targets)}] {t['bvid']} 线上没有合集「{t['target']}」，跳过")
            skip += 1
            continue

        # 先看这条稿件现在到底在哪个合集（以 B 站为准，不信本地记录）
        cur = collections.collection_of_archive(cred, t["aid"])
        cur_title = (cur or {}).get("title") or ""
        if cur_title == t["target"]:
            print(f"[{i}/{len(targets)}] {t['bvid']} 已在「{t['target']}」，跳过")
            with AUDIT.open("a", encoding="utf-8") as f:
                f.write(json.dumps({**t, "status": "already"}, ensure_ascii=False) + "\n")
            skip += 1
            continue

        cid = collections.get_cid(cred, t["aid"])
        if not cid:
            print(f"[{i}/{len(targets)}] {t['bvid']} 拿不到 cid，跳过")
            skip += 1
            continue

        # 已经在别的合集里 → 用 switch 一步换过去（B 站一个稿件只能在一个合集）
        moved_from = ""
        if cur and cur.get("id"):
            good = collections.switch_video(cred, t["aid"], int(season["id"]),
                                            int(season["section_id"]), t["title"])
            moved_from = cur_title
        else:
            good = collections.add_video(cred, int(season["id"]), t["aid"], cid, t["title"])
        if good:
            print(f"[{i}/{len(targets)}] ✅ {t['bvid']} [{cur_title or '未归档'}] → {t['target']}")
            ok += 1
            status = "added"
        else:
            print(f"[{i}/{len(targets)}] ❌ {t['bvid']} → {t['target']} 失败（看上面的 code）")
            fail += 1
            status = "failed"
        with AUDIT.open("a", encoding="utf-8") as f:
            f.write(json.dumps({**t, "status": status, "prev": cur_title,
                                "moved_from": moved_from,
                                "ts": time.strftime("%Y-%m-%d %H:%M:%S")},
                               ensure_ascii=False) + "\n")
        if i < len(targets):
            time.sleep(args.sleep)

    print(f"\n完成：成功 {ok} / 失败 {fail} / 跳过 {skip}")
    return 0 if fail == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
