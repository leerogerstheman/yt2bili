"""LLM 精修：把 Whisper 直译的中文改写得更通顺自然。

只要 config 里填了 api_key 就自动启用；没填就完全走本地直译，不影响主流程。
接口按 OpenAI 兼容格式实现，MiniMax / OpenAI / DeepSeek / 本地 vLLM 都能接。
"""
from __future__ import annotations

import json
import re
import time
from typing import Callable

import requests

from .log import get

log = get()

SYSTEM_PROMPT = (
    "你是一名专业的字幕译者，负责把语音转写出的简体中文口语字幕润色成自然、易读的书面表达。\n"
    "严格规则：\n"
    "1. 只做语言润色，不增加、不删除、不合并信息，也不要改变含义。\n"
    "2. 保持每条字幕独立，不要合并或拆分条目。\n"
    "3. 输出必须是一个 JSON 数组，数组长度与输入完全一致，顺序一致，每项是对应的润色后文本。\n"
    "4. 每条字幕通常不超过 40 个汉字；过长时拆成短句，但条目数不变。\n"
    "5. 专有名词、代码、数字、URL 保持原样。\n"
    "6. 只输出 JSON 数组本身，不要任何解释或代码块标记。"
)


class LLMRefiner:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        timeout: int = 300,
        batch_lines: int = 25,
        max_tokens: int = 8000,
        retries: int = 2,
        proxies: dict | None = None,
        extra_headers: dict | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.batch_lines = max(1, batch_lines)
        self.max_tokens = max_tokens
        self.retries = retries
        # 2026-11-07：切到 opencode zen（OpenAI 兼容端点）后必须走代理 ——
        # opencode.ai 国内直连会 SSL 重置；MiniMax 是国内服务、从来不需要。
        # 代理默认指向本项目自己的 mihomo（proxy.port，默认 7890）。
        self.proxies = None
        if proxies:
            if isinstance(proxies, str):
                p = proxies.strip()
            else:
                p = proxies.get("https") or proxies.get("http")
            if p:
                self.proxies = {"http": p, "https": p}
        # 2026-11-08：opencode zen 的 /zen/go/v1 端点强制要 x-opencode-session，
        # 否则 400 MissingSessionID。值本身随便填（实测 uuid 和固定串都行），
        # 它只用来做路由。其它网关不需要这个头，所以做成可配。
        self.headers = {str(k): str(v) for k, v in (extra_headers or {}).items()}

    @classmethod
    def from_config(cls, cfg) -> "LLMRefiner | None":
        llm = cfg.get("localize.llm", {}) or {}
        key = (llm.get("api_key") or "").strip()
        enabled = bool(llm.get("enabled"))
        if not enabled or not key:
            return None
        return cls(
            base_url=llm.get("base_url") or "https://api.minimaxi.com/v1",
            api_key=key,
            model=llm.get("model") or "MiniMax-M2.7",
            timeout=int(llm.get("timeout") or 300),
            batch_lines=int(llm.get("batch_lines") or 25),
            max_tokens=int(llm.get("max_tokens") or 8000),
            retries=int(llm.get("retries") or 2),
            # proxies 写成字符串也行："http://127.0.0.1:7890"；
            # 不配置就直连（MiniMax 等国内服务直连是最优解）。
            proxies=(llm.get("proxies") or None),
            extra_headers=(llm.get("headers") or None),
        )

    # ── 请求 ──────────────────────────────────────────────────────
    def _chat(self, messages: list[dict]) -> str | None:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if self.headers:
            headers.update(self.headers)
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": self.max_tokens,
        }
        # M3 系列默认带思考，关掉能省一半时间
        if self.model.startswith("MiniMax-M3"):
            payload["thinking"] = {"type": "disabled"}

        last: Exception | None = None
        for attempt in range(1, self.retries + 2):
            try:
                r = requests.post(url, headers=headers, json=payload,
                                  timeout=self.timeout, proxies=self.proxies)
                if r.status_code == 200:
                    data = r.json()
                    return data["choices"][0]["message"]["content"]
                if r.status_code in (429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529):
                    # 529 = MiniMax「当前服务集群负载较高」，是临时过载，值得重试
                    last = RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")
                    log.warning("LLM 可重试错误（第 %d 次）: %s", attempt, last)
                else:
                    log.warning("LLM 请求失败 HTTP %s: %s", r.status_code, r.text[:200])
                    return None
            except Exception as e:  # noqa: BLE001
                last = e
                log.warning("LLM 请求异常（第 %d 次）: %s", attempt, e)
            if attempt <= self.retries:
                # 退避别太短：529 这种「集群负载高」需要等一会儿才缓过来
                time.sleep(min(60, 10 * attempt))
        log.warning("LLM 请求最终失败: %s", last)
        return None

    # ── 精修 ──────────────────────────────────────────────────────
    def refine(self, segments: list, progress: Callable[[int, int], None] | None = None) -> list:
        """返回精修后的 segments（失败时原样返回）。"""
        if not segments:
            return segments

        out = []
        total = len(segments)
        for start in range(0, total, self.batch_lines):
            chunk = segments[start:start + self.batch_lines]
            texts = [s.text for s in chunk]
            refined = self._refine_batch(texts)
            for seg, new_text in zip(chunk, refined):
                if new_text and new_text.strip():
                    seg.original = seg.original or seg.text
                    seg.text = new_text.strip()
                    seg.refined = True
                out.append(seg)
            if progress:
                progress(min(start + self.batch_lines, total), total)
        return out

    def _refine_batch(self, texts: list[str]) -> list[str]:
        user = json.dumps(texts, ensure_ascii=False, indent=2)
        content = self._chat(
            [{"role": "system", "content": SYSTEM_PROMPT},
             {"role": "user", "content": f"请润色以下 {len(texts)} 条字幕：\n{user}"}]
        )
        if not content:
            return texts

        parsed = _parse_json_array(content)
        if parsed is None:
            log.warning("LLM 返回无法解析为 JSON 数组，本批保留原文")
            return texts
        if len(parsed) != len(texts):
            # 长度对不上就按位置尽力对齐，对不上的保留原文
            log.warning("LLM 返回条目数 %d != %d，按位置对齐", len(parsed), len(texts))
            fixed = []
            for i, t in enumerate(texts):
                fixed.append(parsed[i] if i < len(parsed) and isinstance(parsed[i], str) else t)
            return fixed
        return [str(x) for x in parsed]

    def polish(self, texts: list[str], progress: Callable[[int, int], None] | None = None) -> list[str]:
        """只润色已有中文（不翻译）。用于「本地翻译 + LLM 精修」组合。"""
        if not texts:
            return texts
        out: list[str] = []
        total = len(texts)
        for start in range(0, total, self.batch_lines):
            chunk = texts[start:start + self.batch_lines]
            out.extend(self._refine_batch(chunk))
            if progress:
                progress(min(start + self.batch_lines, total), total)
        return out


def _parse_json_array(content: str) -> list | None:
    content = _strip_think(content)
    # 去掉 ```json 包裹
    m = re.search(r"```(?:json)?\s*(.+?)```", content, re.S)
    if m:
        content = m.group(1).strip()
    # 直接尝试
    try:
        data = json.loads(content)
        return data if isinstance(data, list) else None
    except Exception:  # noqa: BLE001
        pass
    # 提取最后一个 [...] 块（前面可能有说明文字）
    blocks = re.findall(r"\[.*\]", content, re.S)
    for b in reversed(blocks):
        try:
            data = json.loads(b)
            if isinstance(data, list):
                return data
        except Exception:  # noqa: BLE001
            continue
    return None


def _strip_think(content: str) -> str:
    """摘掉 <think>…</think> 思考块：里面可能有括号，会干扰 JSON 提取。"""
    content = (content or "").strip()
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S)
    return content.strip()


def _parse_json_object(content: str) -> dict | None:
    """从 LLM 回复里抠出 JSON 对象。

    模型经常在 JSON 前后加话（「好的，这是翻译：」），
    所以先整体试，再退回「最后一个 {...} 块」。
    """
    content = _strip_think(content)
    m = re.search(r"```(?:json)?\s*(.+?)```", content, re.S)
    if m:
        content = m.group(1).strip()
    try:
        data = json.loads(content)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        pass
    blocks = re.findall(r"\{.*\}", content, re.S)
    for b in reversed(blocks):
        try:
            data = json.loads(b)
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            continue
    return None
