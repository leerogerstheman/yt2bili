"""配置加载：YAML + 点路径覆盖。"""
from __future__ import annotations

import copy
import os
import sys
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config.yaml"


def _config_candidates() -> list[Path]:
    """按优先级找配置文件。

    打包成 exe 后要能在 exe 旁边找到 config.yaml，所以把 exe 所在目录
    及其上两级都纳入候选。
    """
    cands: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        cands += [exe_dir / "config.yaml", exe_dir.parent / "config.yaml",
                  exe_dir.parent.parent / "config.yaml"]
    cands.append(DEFAULT_CONFIG)
    cands.append(Path.cwd() / "config.yaml")
    out: list[Path] = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


class Config:
    """点路径访问的配置包装。

    cfg.get("upload.tid")        -> 21
    cfg.get("nope.key", 1)       -> 1
    """

    def __init__(self, data: dict, path: Path | None = None):
        self._data = data
        self.path = path

    @classmethod
    def load(cls, path: str | os.PathLike | None = None, overrides: dict | None = None) -> "Config":
        p = Path(path) if path else None
        if p is None:
            for cand in _config_candidates():
                if cand.exists():
                    p = cand
                    break
            else:
                raise FileNotFoundError(
                    "找不到配置文件 config.yaml，已查找: "
                    + ", ".join(str(c) for c in _config_candidates())
                )
        if not p.exists():
            raise FileNotFoundError(f"配置文件不存在: {p}")
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        cfg = cls(data, p)
        if overrides:
            for dotted, value in overrides.items():
                if value is not None:
                    cfg.set(dotted, value)
        return cfg

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        node = self._data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value

    def section(self, name: str) -> dict:
        v = self.get(name, {})
        return copy.deepcopy(v) if isinstance(v, dict) else {}

    def as_dict(self) -> dict:
        return copy.deepcopy(self._data)

    # ── 常用路径属性 ────────────────────────────────────────────────
    @property
    def workdir(self) -> Path:
        return Path(self.get("workdir", "D:/yt2bili/work"))

    @property
    def logdir(self) -> Path:
        return Path(self.get("logdir", "D:/yt2bili/logs"))

    @property
    def db_path(self) -> Path:
        return Path(self.get("state.db", "D:/yt2bili/state.db"))

    @property
    def channels(self) -> list[dict]:
        return [c for c in self.get("channels", []) or [] if isinstance(c, dict)]

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Config {self.path}>"
