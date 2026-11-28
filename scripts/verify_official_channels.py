"""用真实数据验证官方排除规则的影响面。

跑已投的 117 条 + 状态库里 117 个频道，看：
  · 官方内容有没有被抓住
  · 个人 UP 有没有被误伤
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import official  # noqa: E402
from yt2bili.config import Config  # noqa: E402
from yt2bili.state import StateStore  # noqa: E402

OFFICIAL_HINT = ("playoverwatch", "blizzard", "守望", "原神", "genshin", "arknights",
                 "明日方舟", "honkai", "崩坏", "gundam", "高达", "warhammer",
                 "netflix", "bandai", "アズール", "azur", "yostar")

print("=== 1) 已投稿件逐条判定（用 published.jsonl 的 channel/title）===")
rows = []
for line in Path("published.jsonl").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line:
        continue
    try:
        rows.append(json.loads(line))
    except Exception:
        continue

blocked, kept = [], []
for r in rows:
    ch = str(r.get("channel") or "")
    title = str(r.get("title") or "")
    reason = official.is_official(channel_name=ch, title=title)
    (blocked if reason else kept).append((ch, title, reason))

print(f"  会被挡下：{len(blocked)} / {len(rows)}")
for ch, title, reason in blocked:
    print(f"    ✂ {ch!r:44} {title[:52]}\n        → {reason}")

print(f"\n  保留：{len(kept)}")

print("\n=== 2) 官方关键词命中的条目有没有漏网 ===")
missed = []
for ch, title, reason in kept:
    blob = (ch + " " + title).lower()
    if any(h in blob for h in OFFICIAL_HINT):
        missed.append((ch, title))
if missed:
    print(f"  ⚠ 还有 {len(missed)} 条含官方关键词但没被挡：")
    for ch, title in missed:
        print(f"    - {ch!r:44} {title[:56]}")
else:
    print("  ✅ 没有漏网")

print("\n=== 3) 状态库里的频道判定（有没有误伤个人号）===")
cfg = Config.load()
st = StateStore(cfg.db_path)
by_ch = {}
for v in st.list_videos():
    key = ((v.channel_name or "").strip(), (v.channel_id or "").strip())
    by_ch.setdefault(key, []).append(v)
st.close()

hit, miss = [], []
for (name, cid), vs in by_ch.items():
    if not name:
        continue
    reason = official.match_channel(channel_name=name, channel_id=cid)
    (hit if reason else miss).append((name, cid, len(vs), reason))

print(f"  判为官方：{len(hit)} 个频道")
for name, cid, n, reason in sorted(hit, key=lambda x: -x[2]):
    print(f"    ✂ {name!r:44} id={cid or '-':26} {n} 条  → {reason}")

print(f"\n  判为个人号：{len(miss)} 个频道")
for name, cid, n, reason in sorted(miss, key=lambda x: -x[2])[:25]:
    print(f"    ✓ {name!r:44} id={cid or '-':26} {n} 条")

print("\n=== 4) 边界用例 ===")
CASES = [
    ("PlayOverwatch", "", True),
    ("PlayOverwatch and Blizzard Entertainment", "", True),
    ("Honkai: Star Rail", "", True),
    ("原神-Genshin-公式", "", True),
    ("Arknights Official - Yostar", "", True),
    ("Blizzard Guides", "", True),
    ("Netflix Anime", "", True),
    ("GUNDAM CHANNEL INTL", "", True),
    ("Bandai Namco Entertainment America", "", True),
    ("Warhammer 40,000", "", True),
    ("明日方舟：終末地", "", True),
    ("アズールレーン", "", True),
    ("Hearthstone Films", "", False),
    ("Gunpla Unc", "", False),
    ("Gunpla meli", "", False),
    ("Shadybunny", "", False),
    ("Rarran", "", False),
    ("Flats", "", False),
    ("Cyx", "", False),
    ("RoboKast", "", False),
    ("RegisHearthbin", "", False),
    ("YouSeeGundam", "", False),
    ("Hearthstone Films", "", False),
    ("Mecha Gaikotsu", "", False),
    ("GameGasm", "", False),
    ("Rogue Hobbies", "", False),
    ("Zaxsefei", "", False),
    ("MovieGasm.com", "", False),
    ("PancreasNoWork", "", False),
]
bad = 0
for name, cid, want in CASES:
    got = official.match_channel(channel_name=name, channel_id=cid) is not None
    flag = "✅" if got == want else "❌"
    if got != want:
        bad += 1
    print(f"  {flag} {name!r:44} 期望官方={want} 实际={got}")
print(f"  边界用例失败 {bad} 个")
