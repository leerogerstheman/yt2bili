"""运行时自举：让打包后的 exe 也能用到 torch / transformers 等重依赖。

打包时把 torch 排除掉（几个 GB，不值得塞进 exe），改为运行时从外部
Python 环境把 site-packages 注入 sys.path；注入不了就换一个能 import
torch 的 python 重新执行自己。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

# 这些模块不打包进 exe（体积巨大），运行时从外部环境借用
HEAVY_MODULES = ("torch", "transformers")

# 候选的外部 site-packages 根目录
_EXTRA_SITES = [
    Path(r"F:\yt2bili\.venv\Lib\site-packages"),
    Path(r"D:\Python312\Lib\site-packages"),
    Path(r"C:\Python312\Lib\site-packages"),
    Path(r"C:\Python311\Lib\site-packages"),
]


def _home() -> Path:
    return Path(sys.executable).resolve().parent


def _candidate_sites() -> list[Path]:
    """按优先级列出可能的外部 site-packages。"""
    cands: list[Path] = []

    # 配置文件里指定的 python_home
    try:
        from .config import Config

        cfg = Config.load()
        ph = cfg.get("runtime.python_home")
        if ph:
            cands.append(Path(ph) / "Lib" / "site-packages")
    except Exception:  # noqa: BLE001
        pass

    # exe 旁边的 .venv
    base = _home()
    for parent in (base, base.parent, base.parent.parent):
        cands.append(parent / ".venv" / "Lib" / "site-packages")
        cands.append(parent / "Lib" / "site-packages")

    cands.extend(_EXTRA_SITES)

    out: list[Path] = []
    for c in cands:
        if c and c.is_dir() and c not in out:
            out.append(c)
    return out


def _python_root(py: str) -> Path:
    """python.exe 所在的环境根目录。

    venv:  <root>\\Scripts\\python.exe  -> <root>
    常规:  <root>\\python.exe          -> <root>
    """
    p = Path(py).resolve()
    parent = p.parent
    if parent.name.lower() == "scripts":
        return parent.parent
    return parent


def _site_dirs_for(py: str) -> list[Path]:
    """列出某个 python 解释器能用的 site-packages 目录。

    venv 用 --system-site-packages 创建时，torch 实际装在「基础解释器」的
    site-packages 里，所以要顺着 pyvenv.cfg 找 home/base。
    """
    root = _python_root(py)
    dirs = [root / "Lib" / "site-packages", root / "lib" / "site-packages"]

    cfg = root / "pyvenv.cfg"
    if cfg.exists():
        try:
            for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
                key = line.split("=", 1)[0].strip().lower()
                if key in ("base", "home"):
                    base = Path(line.split("=", 1)[1].strip())
                    dirs.append(base / "Lib" / "site-packages")
                    dirs.append(base / "lib" / "site-packages")
        except Exception:  # noqa: BLE001
            pass
    return dirs


def _has_torch_dir(py: str) -> bool:
    """只查文件、不 import，判断某个 python 环境里有没有装 torch。

    冻结进程里绝对不能 import torch —— PyInstaller 打包的 torch 在进程内
    import 会卡死（加载 nvidia/cudnn DLL 时死锁），只能靠转交执行绕开。
    """
    return any((d / "torch" / "__init__.py").exists() for d in _site_dirs_for(py))


def _try_path_injection() -> bool:
    """把外部 site-packages 塞进 sys.path 再试 import。

    ⚠️ 冻结态下不要用：进程内 import torch 可能直接卡死。
    """
    if getattr(sys, "frozen", False):
        return False
    for site in _candidate_sites():
        s = str(site)
        if s not in sys.path:
            sys.path.append(s)
        try:
            import torch  # noqa: F401

            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _candidate_pythons() -> list[str]:
    out: list[str] = []
    for site in _candidate_sites():
        root = _python_root_from_site(site)
        for name in ("python.exe", "Scripts\\python.exe"):
            p = root / name
            if p.exists() and str(p) not in out:
                out.append(str(p))
    exe = _home() / ".venv" / "Scripts" / "python.exe"
    if exe.exists() and str(exe) not in out:
        out.append(str(exe))
    return out


def _python_root_from_site(site: Path) -> Path:
    """site-packages -> 环境根目录。"""
    root = site.parent.parent
    if root.name.lower() == "lib":
        return root.parent
    return root


def _can_import_torch(py: str) -> bool:
    return _can_import(py, "torch", "transformers")


def _can_import(py: str, *modules: str) -> bool:
    code = "import " + ", ".join(modules)
    try:
        r = subprocess.run(
            [py, "-c", code],
            capture_output=True, timeout=90,
        )
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def python_with(*modules: str) -> str | None:
    """找一个已经装了这些模块的 python 解释器。"""
    if not getattr(sys, "frozen", False):
        return sys.executable
    for py in _candidate_pythons():
        if _can_import(py, *modules):
            return py
    return None


def _package_root() -> Path | None:
    """找到包含 yt2bili 包的目录（打包后要靠它来定位源码入口）。"""
    cands: list[Path] = []
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
        cands += [base, base.parent, base.parent.parent, base.parent.parent.parent]
    cands.append(Path(__file__).resolve().parent.parent)
    for c in cands:
        if (c / "yt2bili" / "__init__.py").exists():
            return c
    return None


def _reexec(py: str, module: str = "yt2bili") -> None:
    """换到能 import torch 的 python 重新执行。"""
    root = _package_root()
    cmd = [py, "-m", module]
    cmd.extend(sys.argv[1:])

    env = os.environ.copy()
    if root:
        env["PYTHONPATH"] = str(root) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
    env["YT2BILI_REEXEC"] = "1"

    sys.stderr.write(f"[yt2bili] 本地化依赖不在当前环境，转用 {py} 重新执行…\n")
    sys.stderr.flush()
    try:
        # 工作目录固定成源码根：`-m` 的 sys.path[0] 就是它，
        # 不固定的话可能从别处 import 到旧版本（症状：新功能不生效）。
        code = subprocess.call(cmd, env=env, cwd=str(root) if root else None)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(f"[yt2bili] 重新执行失败: {e}\n")
        code = 1
    raise SystemExit(code)


def ensure_ml_runtime(needed: bool = True, module: str = "yt2bili") -> bool:
    """确保重依赖可用。返回是否就绪。

    打包后的 exe 会被调用；源码运行时通常已经就绪，直接返回。

    ⚠️ 冻结态下的策略是「一律转交」，绝不进程内 import torch——
    PyInstaller 打包的 torch 在进程内 import 会卡死。
    """
    if not needed:
        return True
    if not getattr(sys, "frozen", False):
        return True

    if os.environ.get("YT2BILI_REEXEC"):
        return True  # 已经转交过一次，别套娃

    for py in _candidate_pythons():
        if _has_torch_dir(py):
            _reexec(py, module)
            return True

    log_msg = (
        "[yt2bili] 找不到带 torch 的外部 Python 环境，"
        "本地化功能不可用（其它功能正常）。"
        "请安装到 F:\\yt2bili\\.venv 或 D:\\Python312，"
        "或在 config.yaml 里设置 runtime.python_home。"
    )
    try:
        sys.stderr.write(log_msg + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    return False


def ml_status() -> dict:
    """给 Web 控制台用的依赖状态。"""
    ok = True
    detail = ""
    try:
        import torch

        detail = f"torch {torch.__version__}"
        if torch.cuda.is_available():
            detail += " / CUDA 可用"
        else:
            detail += " / 仅 CPU"
    except Exception as e:  # noqa: BLE001
        ok = False
        detail = f"缺失: {type(e).__name__}"
    return {"ok": ok, "detail": detail}
