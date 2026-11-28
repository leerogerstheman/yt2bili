"""把 B站 活动页的活动名同步进 upload_pixiv.py 的 ACTIVITY_TAGS。

B站没有公开的「活动列表」接口（member.bilibili.com 那几个 /activity/list 全是 404），
所以这里走反方向：给一个活动页 URL，抓 <title> 当活动名写进映射表。
版本一换，把新活动页链接丢进来重跑一次就行。

用法：
    python sync_activity.py --list
    python sync_activity.py --game zzz --url https://www.bilibili.com/blackboard/era/QKyBzxCD0fdT6vGH.html
    python sync_activity.py --game hsr --url ... --game endfield --url ...
"""
import argparse
import re
import sys
import urllib.request
from pathlib import Path

TARGET = Path(__file__).with_name("upload_pixiv.py")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

BLOCK_RE = re.compile(r"ACTIVITY_TAGS = \{.*?\n\}", re.S)


def read_map(text: str) -> dict:
    m = re.search(r"ACTIVITY_TAGS = \{(.*?)\n\}", text, re.S)
    out = {}
    if not m:
        return out
    for line in m.group(1).splitlines():
        mm = re.match(r'\s*"([^"]+)":\s*"([^"]+)",', line)
        if mm:
            out[mm.group(1)] = mm.group(2)
    return out


def render_map(mapping: dict) -> str:
    lines = ["ACTIVITY_TAGS = {"]
    for k in sorted(mapping):
        lines.append(f'    "{k}": "{mapping[k]}",')
    lines.append("}")
    return "\n".join(lines)


def fetch_title(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=25) as r:
        html = r.read().decode("utf-8", "replace")
    m = re.search(r"<title>(.*?)</title>", html, re.S)
    if not m:
        raise SystemExit(f"页面上没有 <title>：{url}")
    return re.sub(r"\s+", " ", m.group(1)).strip()


def main() -> int:
    ap = argparse.ArgumentParser(description="同步 B站 活动名到 ACTIVITY_TAGS")
    ap.add_argument("--game", action="append", help="游戏 key，可重复")
    ap.add_argument("--url", action="append", help="对应的活动页 URL，可重复")
    ap.add_argument("--list", action="store_true", help="只打印当前映射")
    args = ap.parse_args()

    text = TARGET.read_text(encoding="utf-8")
    mapping = read_map(text)

    if args.list or not args.game:
        for k, v in sorted(mapping.items()):
            print(f"  {k:<10} {v}")
        return 0

    if len(args.game) != len(args.url or []):
        raise SystemExit("--game 和 --url 数量要一一对应")

    for g, u in zip(args.game, args.url):
        title = fetch_title(u)
        mapping[g] = title
        print(f"  {g:<10} -> {title}")

    new_block = render_map(mapping)
    if BLOCK_RE.search(text):
        text = BLOCK_RE.sub(new_block, text, count=1)
    else:
        raise SystemExit("没找到 ACTIVITY_TAGS 块，文件被改过了？")
    TARGET.write_text(text, encoding="utf-8")
    print(f"已写入 {TARGET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
