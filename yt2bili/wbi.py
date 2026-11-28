"""WBI 签名（B站 web 接口的通用鉴权）。

x/space/arc/search 这类接口现在要求 wbi 签名 + wts，
不带就返回 412。签名算法：
  1. 从 nav 接口拿 img_url / sub_url 的文件名
  2. 按固定置换表重排拼接，取前 32 位 = mixin_key
  3. 参数按 key 排序 + 拼上 mixin_key，md5 = w_rid
"""
from __future__ import annotations

import hashlib
import time
import urllib.parse

import requests

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def get_mixin_key(img_url: str, sub_url: str) -> str:
    img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
    raw = img_key + sub_key
    return "".join(raw[i] for i in MIXIN_KEY_ENC_TAB if i < len(raw))[:32]


def sign(params: dict, mixin_key: str) -> dict:
    """给参数加上 wts 和 w_rid。"""
    p = {k: v for k, v in params.items() if v is not None and v != ""}
    p["wts"] = int(time.time())
    p = dict(sorted(p.items()))
    query = urllib.parse.urlencode(p)
    p["w_rid"] = hashlib.md5((query + mixin_key).encode()).hexdigest()
    return p


def fetch_mixin_key(session: requests.Session | None = None) -> str | None:
    s = session or requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://www.bilibili.com/"})
    try:
        d = s.get("https://api.bilibili.com/x/web-interface/nav", timeout=15).json()
        wbi = ((d.get("data") or {}).get("wbi_img") or {})
        img, sub = wbi.get("img_url"), wbi.get("sub_url")
        if not img or not sub:
            return None
        return get_mixin_key(img, sub)
    except Exception:  # noqa: BLE001
        return None
