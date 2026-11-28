"""补字幕：定时发布的稿件在放出前挂不上字幕，这里在放出后补上。

为什么需要（2026-11-02）：加了 `schedule_publish`（B 站 dtime）之后，
稿件审核通过但**不会立刻放出**，这时 `x/player/pagelist` 返回 404、
`x/web-interface/view` 返回 62003，拿不到分P 的 cid，字幕接口就没法调。
主流水线会把字幕另存到 `F:\\yt2bili\\subtitles\\<bvid>.json`，等放出后由这里补。

用法：
    python scripts/fix_subtitles.py            # 补一遍（能补的补，没放出的跳过）
    python scripts/fix_subtitles.py --dry
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from yt2bili import config as cfg_mod, upload  # noqa: E402


def mark_manifest(cfg, bvid: str) -> int:
    """把账本里这条的 subtitle_uploaded 改成 true。返回改动条数。"""
    path = Path(cfg.get("cleanup.manifest"))
    if not path.exists():
        return 0
    rows = []
    changed = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001
            rows.append(line)
            continue
        if r.get("bvid") == bvid and not r.get("subtitle_uploaded"):
            r["subtitle_uploaded"] = True
            changed += 1
        rows.append(json.dumps(r, ensure_ascii=False))
    if changed:
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return changed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    cfg = cfg_mod.Config.load(ROOT / "config.yaml")
    cred = upload.load_credential(cfg.get("upload.credential_file"))
    if not cred:
        print("[补字幕] 拿不到 B 站凭据，退出")
        return 2

    stash = Path(cfg.workdir).parent / "subtitles"
    files = sorted(stash.glob("*.json")) if stash.exists() else []
    if not files:
        print("[补字幕] 没有待补的字幕")
        return 0

    print(f"[补字幕] 待补 {len(files)} 条")
    done = skipped = failed = 0
    for f in files:
        bvid = f.stem
        try:
            upload.fetch_cid(bvid, wait_seconds=0)
        except Exception:  # noqa: BLE001
            print(f"  {bvid}: 还没放出，跳过")
            skipped += 1
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"  {bvid}: 字幕文件读不了（{e}），删掉")
            if not args.dry:
                f.unlink(missing_ok=True)
            failed += 1
            continue
        try:
            ok = upload.upload_subtitle(
                bvid, data, cred=cred,
                lan=str(cfg.get("upload.subtitle_lan", "zh-Hans")),
                sign=bool(cfg.get("upload.subtitle_sign", False)),
                wait_seconds=0,
            )
        except upload.SubtitleRejected as e:
            print(f"  {bvid}: B 站拒收（{e}），放弃这条字幕")
            if not args.dry:
                f.unlink(missing_ok=True)
            failed += 1
            continue
        except Exception as e:  # noqa: BLE001
            print(f"  {bvid}: 补字幕失败 {str(e)[:80]}")
            failed += 1
            continue
        if ok:
            print(f"  {bvid}: 字幕已补上")
            if not args.dry:
                f.unlink(missing_ok=True)
                mark_manifest(cfg, bvid)
            done += 1
        else:
            print(f"  {bvid}: 接口没报错但也没成功，留着下次再来")
            failed += 1

    print(f"[补字幕] 成功 {done}｜跳过（未放出）{skipped}｜失败 {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
