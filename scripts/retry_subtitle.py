"""给已发布的稿件补传字幕轨（用于修复测试后重试）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import upload  # noqa: E402

BVID = sys.argv[1] if len(sys.argv) > 1 else "BV1Fsni6sE1i"
SUB = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(r"F:\yt2bili\work_backup\subtitle.json")

# 本次测试的字幕内容（与本地生成的 subtitle.json 一致）
FALLBACK = {
    "font_size": 0.4,
    "font_color": "#FFFFFF",
    "background_alpha": 0.5,
    "background_color": "#000000",
    "stroke": "none",
    "body": [
        {"from": 0.0, "to": 4.0, "location": 2, "content": "好了,我们到了,大象之一"},
        {"from": 4.0, "to": 8.0, "location": 2, "content": "这些家伙最酷的就是他们有"},
        {"from": 8.0, "to": 12.0, "location": 2, "content": "真的,真的,真的,真的,非常长"},
        {"from": 12.0, "to": 16.0, "location": 2, "content": "防线,这很酷。"},
        {"from": 16.0, "to": 20.0, "location": 2, "content": "说得差不多就是这些了"},
    ],
}


def main() -> int:
    data = json.loads(SUB.read_text(encoding="utf-8")) if SUB.exists() else FALLBACK
    SUB.parent.mkdir(parents=True, exist_ok=True)
    if not SUB.exists():
        SUB.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    cred = upload.load_credential(r"F:\yt2bili\credentials.json")
    if not cred:
        print("没有凭据")
        return 1

    try:
        ok = upload.upload_subtitle(BVID, data, cred=cred, lan="zh", sign=False)
    except upload.SubtitleRejected as e:
        print("B 站拒收这份字幕（不重试）:", e)
        return 1
    print("字幕上传:", "成功" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
