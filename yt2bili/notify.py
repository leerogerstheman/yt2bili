"""投稿结果通知（Webhook）。

无人值守最缺的一块：不用守着屏幕也知道每条视频投没投上。

支持三种现成格式 + 一种通用格式：
  · wecom       企业微信群机器人
  · dingtalk    钉钉群机器人
  · telegram    Telegram Bot（要额外给 chat_id）
  · raw         通用 Webhook，直接 POST 一段 JSON

设计原则：**通知永远不能影响主流程**。
发不出去只记一条日志，不能让一条已经投成功的稿件变成「失败」。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import requests

from .log import get

log = get()

PRESETS = ("wecom", "dingtalk", "telegram", "raw")

# 默认关心的事件
DEFAULT_EVENTS = ("publish_ok", "publish_fail", "skip", "login_fail")

_EVENT_CN = {
    "publish_ok": "✅ 投稿成功",
    "publish_fail": "❌ 投稿失败",
    "skip": "⏭ 跳过",
    "login_fail": "🔑 登录失效",
    "rate_limit": "⏸ 限频等待",
    "collection_ok": "🗂 已归入合集",
    "rate_limit_stop": "🛑 频控收工",
    "proxy_fail": "🌐 代理异常",
    "scheduled_publish_fail": "⏰ 定时发布失败",
}

# 这些事件会**额外**落盘到 logs/alerts.jsonl（不依赖 webhook 有没有配）。
# 目的：无人值守时出事没人知道 —— 2026-11-01 那次从 07:56 撞墙空转到 13:49
# 才被发现，就是因为通知没开、日志也没人看。
ALERT_EVENTS = ("publish_fail", "rate_limit", "rate_limit_stop",
                "login_fail", "proxy_fail", "scheduled_publish_fail",
                "selfcheck")

# 「同因持续」类事件：一次故障会连续多轮触发，冷却放到 2 小时。
# 2026-11-14 实测：代理挂了 30 分钟内刷了 8 条一模一样的 proxy_fail，
# 把真正需要看的 publish_fail 挤到尾巴上。放长冷却不影响发现问题
# （第一条一定会记），只是不再重复喊。
_PERSISTENT_EVENTS = ("proxy_fail", "login_fail", "rate_limit", "rate_limit_stop")


def alert(cfg: Any, title: str, text: str, level: str = "warn",
          event: str = "selfcheck") -> None:
    """直接往 alerts.jsonl 写一条告警（给自检脚本用）。

    和 `notify()` 的区别：不看 webhook 开没开、不按事件去重 ——
    去重是按**内容**做的（最近 20 行里出现过同样的文字就跳过），
    这样同一批问题重复跑不会刷屏，但不同问题都能记下来。
    """
    try:
        path = Path(cfg.logdir) / "alerts.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        line_text = f"{title} | {text}".replace("\n", " ")[:600]
        try:
            with path.open("r", encoding="utf-8") as f:
                tail = f.readlines()[-20:]
            for line in tail:
                try:
                    o = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if o.get("text") == line_text:
                    return
        except FileNotFoundError:
            pass
        rec = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            "level": level,
            "text": line_text,
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("写告警失败（忽略）: %s", e)


def _append_alert(cfg: Any, event: str, fields: dict) -> None:
    """把告警追加到 <logdir>/alerts.jsonl（一行一条 JSON，方便外部轮询）。

    同类事件做冷却，避免刷屏：
      · 默认 30 分钟
      · 「同因持续」类（proxy_fail / login_fail / rate_limit*）2 小时 ——
        代理挂了是每轮都会重试失败，30 分钟一条等于一次故障刷 4-8 行
        （2026-11-14 实测 8 行），放到 2 小时既不会漏，也不会淹没别的告警。
    冷却时长可以在 config 的 notify.dedupe_minutes / notify.dedupe_minutes_persistent 覆盖。
    """
    try:
        path = Path(cfg.logdir) / "alerts.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        last_ts, last_event = 0.0, ""
        try:
            with path.open("r", encoding="utf-8") as f:
                tail = f.readlines()[-5:]
            for line in reversed(tail):
                try:
                    o = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                last_event = str(o.get("event") or "")
                last_ts = time.mktime(time.strptime(o.get("ts", ""), "%Y-%m-%d %H:%M:%S"))
                break
        except Exception:  # noqa: BLE001
            pass
        if event in _PERSISTENT_EVENTS:
            window = float(_cfg(cfg, "dedupe_minutes_persistent", 120) or 120) * 60
        else:
            window = float(_cfg(cfg, "dedupe_minutes", 30) or 30) * 60
        if last_event == event and now - last_ts < window:
            return
        rec = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            "level": "error" if event in ("login_fail", "proxy_fail") else "warn",
            "text": build_text(event, fields).replace("\n", " | ")[:600],
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("写告警文件失败（忽略）: %s", e)


def _cfg(cfg: Any, key: str, default: Any = None) -> Any:
    return cfg.get(f"notify.{key}", default)


def enabled(cfg: Any) -> bool:
    """通知是否开着。"""
    if not bool(_cfg(cfg, "enabled", False)):
        return False
    return bool(str(_cfg(cfg, "webhook", "") or "").strip())


def wanted_events(cfg: Any) -> set[str]:
    raw = _cfg(cfg, "events", None)
    if raw is None:
        return set(DEFAULT_EVENTS)
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.replace(",", " ").split()]
    return {str(x) for x in raw} or set(DEFAULT_EVENTS)


def _fmt_duration(sec: float) -> str:
    sec = int(max(0, sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}小时{m}分"
    if m:
        return f"{m}分{s}秒"
    return f"{s}秒"


def build_text(event: str, fields: dict) -> str:
    """拼一条人能看的通知。"""
    head = _EVENT_CN.get(event, event)
    lines = [head]
    title = str(fields.get("title") or "").strip()
    if title:
        lines.append(f"标题：{title}")
    for key, label in (("bvid", "稿件"), ("video_id", "源视频"), ("channel", "频道")):
        v = str(fields.get(key) or "").strip()
        if v:
            lines.append(f"{label}：{v}")
    dur = fields.get("duration")
    if dur:
        try:
            lines.append(f"时长：{_fmt_duration(float(dur))}")
        except Exception:  # noqa: BLE001
            pass
    err = str(fields.get("error") or "").strip()
    if err:
        lines.append(f"原因：{err[:300]}")
    extra = fields.get("note")
    if extra:
        lines.append(str(extra))
    url = str(fields.get("url") or "").strip()
    if url:
        lines.append(f"链接：{url}")
    return "\n".join(lines)


def build_payload(preset: str, text: str, fields: dict, cfg: Any = None) -> dict:
    """按平台格式组装请求体。"""
    preset = (preset or "raw").strip().lower()
    if preset == "wecom":
        return {"msgtype": "text", "text": {"content": text}}
    if preset == "dingtalk":
        return {"msgtype": "text", "text": {"content": text}}
    if preset == "telegram":
        payload: dict = {"text": text}
        chat = str(_cfg(cfg, "telegram_chat_id", "") or "").strip()
        if chat:
            payload["chat_id"] = chat
        return payload
    # raw：直接给通用 JSON，字段名用英文，方便对方自己解析
    payload = {"event": fields.get("_event", ""), "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
    for k, v in fields.items():
        if k.startswith("_"):
            continue
        payload[k] = v
    payload["text"] = text
    return payload


def notify(cfg: Any, event: str, **fields: Any) -> bool:
    """发一条通知。返回是否发出去了。

    任何异常都吞掉 —— 通知是锦上添花，不能因为它把主流程带崩。
    """
    try:
        # 重要事件先落盘（跟 webhook 开没开无关），再走 webhook
        if event in ALERT_EVENTS:
            _append_alert(cfg, event, fields)
        if not enabled(cfg):
            return False
        if event not in wanted_events(cfg):
            return False
        url = str(_cfg(cfg, "webhook", "") or "").strip()
        if not url:
            return False
        preset = str(_cfg(cfg, "preset", "raw") or "raw").strip().lower()
        text = build_text(event, fields)
        payload = build_payload(preset, text, {**fields, "_event": event}, cfg)
        timeout = float(_cfg(cfg, "timeout", 10) or 10)
        headers = {"Content-Type": "application/json"}
        extra = _cfg(cfg, "headers", None)
        if isinstance(extra, dict):
            headers.update({str(k): str(v) for k, v in extra.items()})
        r = requests.post(url, json=payload, headers=headers, timeout=timeout)
        if r.status_code >= 400:
            log.warning("通知发送失败: HTTP %s %s", r.status_code, r.text[:120])
            return False
        log.info("通知已发送（%s）: %s", event, text.splitlines()[0])
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("通知发送异常（忽略）: %s", e)
        return False


def notify_available(cfg: Any) -> tuple[bool, str]:
    """给 Web 控制台用：能不能发通知、缺什么。"""
    if not bool(_cfg(cfg, "enabled", False)):
        return False, "通知没开"
    url = str(_cfg(cfg, "webhook", "") or "").strip()
    if not url:
        return False, "没填 webhook 地址"
    preset = str(_cfg(cfg, "preset", "raw") or "raw").strip().lower()
    if preset not in PRESETS:
        return False, f"preset 得是 {PRESETS} 之一，现在是 {preset}"
    if preset == "telegram" and not str(_cfg(cfg, "telegram_chat_id", "") or "").strip():
        return False, "Telegram 还要填 chat_id"
    return True, "正常"
