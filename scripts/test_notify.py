"""Webhook 通知的单测。

要点：
  · 没开 / 没填地址 -> 什么都不发
  · 事件过滤：不在 events 列表里的事件不发
  · 三种平台的报文格式要对（企业微信/钉钉/Telegram 各不一样）
  · **通知发不出去不能抛异常** —— 主流程已经被投成功了，不能因为通知挂了就翻车
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili import notify  # noqa: E402
from yt2bili.config import Config  # noqa: E402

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


class _FakeResp:
    def __init__(self, code=200, text="ok"):
        self.status_code = code
        self.text = text


class _FakeSession:
    """假的 requests.post，记录发出去的请求。"""

    def __init__(self, code=200):
        self.calls: list[tuple] = []
        self.code = code

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return _FakeResp(self.code)


def _cfg(tmp: Path, **kw) -> Config:
    base = {
        "notify.enabled": True,
        "notify.webhook": "https://example.invalid/hook",
        "notify.preset": "raw",
        "notify.events": ["publish_ok", "publish_fail"],
        "notify.timeout": 5,
    }
    base.update(kw)
    return Config.load(overrides=base)


def test_disabled(tmp: Path) -> None:
    print("\n[1] 没开 / 没填地址 -> 不发")
    cfg = _cfg(tmp, **{"notify.enabled": False})
    sess = _FakeSession()
    orig = notify.requests.post
    notify.requests.post = sess.post
    try:
        r = notify.notify(cfg, "publish_ok", title="x")
    finally:
        notify.requests.post = orig
    check("关着的时候返回 False", r is False)
    check("没有发出任何请求", not sess.calls, str(len(sess.calls)))

    cfg2 = _cfg(tmp, **{"notify.webhook": ""})
    sess2 = _FakeSession()
    notify.requests.post = sess2.post
    try:
        r = notify.notify(cfg2, "publish_ok", title="x")
    finally:
        notify.requests.post = orig
    check("没地址也不发", r is False and not sess2.calls)


def test_event_filter(tmp: Path) -> None:
    print("\n[2] 事件过滤")
    cfg = _cfg(tmp)
    sess = _FakeSession()
    orig = notify.requests.post
    notify.requests.post = sess.post
    try:
        r = notify.notify(cfg, "skip", title="x")   # skip 不在 events 里
    finally:
        notify.requests.post = orig
    check("不在 events 里的事件不发", r is False and not sess.calls)

    sess2 = _FakeSession()
    notify.requests.post = sess2.post
    try:
        r = notify.notify(cfg, "publish_ok", title="x")
    finally:
        notify.requests.post = orig
    check("在 events 里的事件会发", r is True and len(sess2.calls) == 1)


def test_payload_formats(tmp: Path) -> None:
    print("\n[3] 各平台的报文格式")
    fields = {"title": "测试标题", "bvid": "BV1abc", "video_id": "xyz",
              "channel": "某频道", "error": "出错了", "url": "https://b23.tv/BV1abc"}

    p = notify.build_payload("wecom", "内容", fields, None)
    check("企业微信格式", p.get("msgtype") == "text"
          and p.get("text", {}).get("content") == "内容", json.dumps(p, ensure_ascii=False))

    p = notify.build_payload("dingtalk", "内容", fields, None)
    check("钉钉格式", p.get("msgtype") == "text"
          and p.get("text", {}).get("content") == "内容", json.dumps(p, ensure_ascii=False))

    cfg = _cfg(tmp, **{"notify.telegram_chat_id": "12345"})
    p = notify.build_payload("telegram", "内容", fields, cfg)
    check("Telegram 带 chat_id", p.get("chat_id") == "12345" and p.get("text") == "内容",
          json.dumps(p, ensure_ascii=False))

    p = notify.build_payload("raw", "内容", {**fields, "_event": "publish_ok"}, None)
    check("通用格式是扁平 JSON", p.get("event") == "publish_ok"
          and p.get("bvid") == "BV1abc" and "text" in p, json.dumps(p, ensure_ascii=False))


def test_text(tmp: Path) -> None:
    print("\n[4] 通知正文")
    t = notify.build_text("publish_ok", {
        "title": "标题在这里", "bvid": "BV1zzz", "video_id": "abc",
        "channel": "频道名", "duration": 754, "url": "https://b23.tv/BV1zzz",
    })
    check("带事件名", "投稿成功" in t, t.splitlines()[0])
    check("带标题", "标题在这里" in t)
    check("带稿件号", "BV1zzz" in t)
    check("带频道", "频道名" in t)
    check("时长可读", "12分" in t, t)
    check("带链接", "b23.tv" in t)

    t2 = notify.build_text("publish_fail", {"title": "T", "error": "磁盘满了"})
    check("失败带原因", "磁盘满了" in t2)
    check("失败标题对", "投稿失败" in t2)


def test_never_raises(tmp: Path) -> None:
    print("\n[5] 通知发不出去不能影响主流程")

    class _Boom:
        def post(self, *a, **k):
            raise RuntimeError("网络炸了")

    cfg = _cfg(tmp)
    orig = notify.requests.post
    notify.requests.post = _Boom().post
    try:
        r = notify.notify(cfg, "publish_ok", title="x")
    finally:
        notify.requests.post = orig
    check("发不出去返回 False，不抛异常", r is False)

    class _Err:
        status_code = 500
        text = "server error"

    class _S:
        def post(self, *a, **k):
            return _Err()

    notify.requests.post = _S().post
    try:
        r = notify.notify(cfg, "publish_ok", title="x")
    finally:
        notify.requests.post = orig
    check("HTTP 500 也只是返回 False", r is False)


def test_available(tmp: Path) -> None:
    print("\n[6] 能不能发通知的自检")
    ok, why = notify.notify_available(_cfg(tmp))
    check("配全了就说正常", ok is True, why)

    ok, why = notify.notify_available(_cfg(tmp, **{"notify.enabled": False}))
    check("关着就说不通", ok is False, why)

    ok, why = notify.notify_available(_cfg(tmp, **{"notify.webhook": ""}))
    check("没地址就说不通", ok is False, why)

    ok, why = notify.notify_available(_cfg(tmp, **{"notify.preset": "zzz"}))
    check("preset 不认识就说不通", ok is False, why)

    ok, why = notify.notify_available(_cfg(tmp, **{"notify.preset": "telegram"}))
    check("Telegram 缺 chat_id 要说清楚", ok is False and "chat_id" in why, why)


def main() -> int:
    print("=== Webhook 通知 ===")
    with tempfile.TemporaryDirectory(prefix="yt2bili_notify_") as td:
        tmp = Path(td)
        test_disabled(tmp)
        test_event_filter(tmp)
        test_payload_formats(tmp)
        test_text(tmp)
        test_never_raises(tmp)
        test_available(tmp)
    print(f"\n结果：{OK} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
