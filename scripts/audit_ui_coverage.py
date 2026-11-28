"""审计：config.yaml 里每个配置项，在 Web 控制台有没有入口。

判定口径：
  可见 = 有控件能显示它的值
  可改 = 能从界面改回去
  只读 = 只显示（没有编辑控件）
  无入口 = 面板里完全没有，只能手改 config.yaml

用法：python scripts\audit_ui_coverage.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yt2bili.config import Config  # noqa: E402

# ── Web 控制台实际有控件的路径（从前端 app.js 的 load/save 逐条核对）───
UI_EDITABLE = {
    "channels.name", "channels.id", "channels.enabled",
    "channels.max_items", "channels.skip_keywords",
    "upload.enabled", "upload.tid", "upload.subtitle_lan", "upload.subtitle_sign",
    "upload.copyright", "upload.source", "upload.tags", "upload.title_template",
    "upload.desc_template", "upload.dynamic", "upload.cover_ratio",
    "upload.cover_from_second", "upload.upload_retries",
    "upload.up_close_danmaku", "upload.up_close_reply",
    "upload.smart_tag_keep_static", "upload.daily_limit",
    "upload.rolling_24h_limit", "upload.min_interval_minutes",
    "upload.publish_hours", "upload.auto_qr_login",
    "localize.language", "localize.llm.enabled", "localize.llm.api_key",
    "localize.llm.base_url", "localize.llm.model", "localize.llm.mode",
    "metadata.enabled", "metadata.title", "metadata.description",
    "metadata.tags", "metadata.tag_count", "metadata.max_desc_chars",
    "metadata.local_fallback",
    "filters.blocked_channels", "filters.blocked_creators",
    "filters.blocked_topics", "filters.blocked_descriptions",
    "filters.blocked_patterns",
    # 官方频道排除（2026-10-25 新增）
    "filters.languages", "filters.block_official_channels",
    "filters.official_channels",
    "collections.enabled", "collections.auto_create", "collections.match_desc",
    "collections.rules.name", "collections.rules.match",
    "collections.rules.source_contains",
    "notify.enabled", "notify.webhook", "notify.preset",
    "notify.telegram_chat_id", "notify.events",
    # 栏目（2026-10-25 新增的编辑入口）
    "sections.enabled", "sections.per_round",
    "sections.discovery_interval_minutes", "sections.queries_per_pass",
    "sections.backlog_per_section", "sections.candidate_max_age_days",
    "sections.rules.name", "sections.rules.daily_limit", "sections.rules.window",
    "sections.rules.min_views", "sections.rules.max_age_days",
    "sections.rules.min_duration", "sections.rules.max_duration",
    "sections.rules.queries", "sections.rules.exclude_channels",
    "sections.rules.skip_keywords",
}

# 只显示、不能改的（面板上能看到状态/只读卡片）
UI_READONLY = {
    "upload.credential_file",   # 登录卡片里显示登录状态
}


def leaves(data, prefix: str = "") -> list[str]:
    out: list[str] = []
    if isinstance(data, dict):
        for k, v in data.items():
            p = f"{prefix}.{k}" if prefix else str(k)
            out.extend(leaves(v, p))
    elif isinstance(data, list):
        if not data:
            out.append(prefix)
        else:
            for item in data:
                out.extend(leaves(item, prefix + "[]"))
    else:
        out.append(prefix)
    return out


def main() -> int:
    cfg = Config.load()
    paths = leaves(cfg.as_dict())

    covered, readonly, missing = [], [], []
    for p in paths:
        # 列表元素路径归一：channels[].name -> channels.name
        norm = p.replace("[]", "")
        if norm in UI_EDITABLE:
            covered.append((p, norm))
        elif norm in UI_READONLY:
            readonly.append((p, norm))
        else:
            missing.append((p, norm))

    total = len(paths)
    print("=" * 66)
    print(f"config.yaml 共 {total} 个配置项")
    print(f"  Web 可改： {len(covered)}")
    print(f"  Web 只读： {len(readonly)}")
    print(f"  无入口  ： {len(missing)}")
    print("=" * 66)

    # 按顶层段汇总缺口
    print("\n【没有 Web 入口的配置项】")
    by_sec: dict[str, list[str]] = {}
    for p, norm in missing:
        sec = norm.split(".")[0]
        by_sec.setdefault(sec, []).append(norm)
    for sec, ps in by_sec.items():
        uniq = sorted(set(ps))
        print(f"\n  ▸ {sec}（{len(uniq)} 项）")
        for x in uniq:
            print(f"      {x}")

    print("\n" + "=" * 66)
    print("结论：" + (
        "面板已覆盖全部配置项" if not missing
        else f"有 {len(set(n for _, n in missing))} 项配置只能手改 config.yaml"
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
