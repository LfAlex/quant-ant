"""代码版本标识：git short sha + 工作树脏标记，失败时回退环境变量。

报告里只写 `git rev-parse --short HEAD` 会撒谎：工作树脏的时候，同一个 sha 对应无数份
实际跑过回测的代码（票 55 的两份锚点报告都记 `741fb85`，而当时树上有几百个未提交改动）。
脏的时候追加源码内容指纹，让版本号能唯一确定一份代码。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HASHED_DIRS = ("quant", "scripts")
HASHED_FILES = ("pyproject.toml", "requirements.lock", "scripts/bootstrap_db.sql")
FINGERPRINT_CHARS = 8


def _git(*args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:  # noqa: BLE001 - 版本信息缺失不阻塞调用方
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _dirty_files() -> list[str]:
    out = _git("status", "--porcelain", "--untracked-files=normal")
    if out is None:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _tracked_source_paths() -> list[str]:
    """参与指纹计算的源码清单（含未跟踪的 .py，排除被忽略的）。"""
    listed: list[str] = []
    for path in HASHED_FILES:
        listed.append(path)
    out = _git("ls-files", "-co", "--exclude-standard", "--", *HASHED_DIRS)
    if out:
        listed.extend(line.strip() for line in out.splitlines() if line.strip())
    return sorted(set(listed))


@lru_cache(maxsize=1)
def source_fingerprint() -> str:
    """源码内容指纹：脏工作树下用来区分「到底是哪一份代码」。"""
    digest = hashlib.sha256()
    for rel in _tracked_source_paths():
        file_path = ROOT / rel
        try:
            digest.update(rel.encode("utf-8"))
            digest.update(file_path.read_bytes())
        except OSError:
            digest.update(f"{rel}:missing".encode())
    return digest.hexdigest()[:FINGERPRINT_CHARS]


def code_version() -> str | None:
    """当前代码版本：干净树给 short sha，脏树给 `short sha+dirty-<源码指纹>`。"""
    out = _git("rev-parse", "--short", "HEAD")
    sha = out.strip() if out else ""
    if not sha:
        return os.environ.get("QUANT_CODE_VERSION")
    if not _dirty_files():
        return sha
    return f"{sha}+dirty-{source_fingerprint()}"


def version_detail() -> dict[str, object]:
    """版本拆解，供报告里同时给出 sha、脏标记与指纹。"""
    out = _git("rev-parse", "--short", "HEAD")
    sha = out.strip() if out else None
    changed = _dirty_files()
    return {
        "sha": sha,
        "dirty": bool(changed),
        "changed_entries": len(changed),
        "source_fingerprint": source_fingerprint() if changed else None,
        "code_version": code_version(),
    }
