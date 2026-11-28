"""只读：把创作中心列表里指定稿件的字段摊开看。"""
import json
import sys

sys.path.insert(0, r"F:\yt2bili")
from yt2bili import config as cfg_mod, upload  # noqa: E402
from yt2bili.collections import _session  # noqa: E402

want = sys.argv[1] if len(sys.argv) > 1 else "BV"
cfg = cfg_mod.Config.load()
cred = upload.load_credential(cfg.get("upload.credential_file"))
s = _session(cred)
r = s.get("https://member.bilibili.com/x2/creative/web/archives/sp",
          params={"pn": 1, "ps": 20}, timeout=20)
items = ((r.json() or {}).get("data") or {}).get("arc_audits") or []
for it in items:
    a = it.get("Archive") or {}
    if want in str(a.get("bvid", "")) or "pixiv" in str(a.get("title", "")):
        print("=" * 66)
        print("整条记录（只挑非空字段）：")
        flat = {}
        for group, val in list(a.items()) + [(k, v) for k, v in it.items() if k != "Archive"]:
            if val in (None, "", [], {}, 0):
                continue
            flat[str(group)] = val if not isinstance(val, (dict, list)) else json.dumps(val, ensure_ascii=False)[:300]
        for k in sorted(flat):
            print(f"  {k:22} = {str(flat[k])[:220]}")
