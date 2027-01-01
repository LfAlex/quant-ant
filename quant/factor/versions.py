"""因子版本定义与线上解析优先级（票 101）。

定义按 `(name, version)` 永久保留；`factor_registry` 只保存当前默认指针。
线上已发布策略按血缘里的版本加载，staging 版本不得进入真实解析。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.core.db import require_row
from quant.factor.registry import FactorSpec
from quant.lineage import compute_dict_hash

FACTOR_STATUSES = ("staging", "active", "deprecated", "retired")
SOURCE_TYPES = ("manual", "ai")
LAST_EDITORS = ("manual", "ai", "system")
_LOADABLE_STATUSES = ("active", "deprecated", "retired")


class FactorVersionError(ValueError):
    code = "FACTOR_VERSION_INVALID"

    def __init__(self, message: str, detail: Mapping[str, Any] | None = None) -> None:
        self.message = message
        self.detail = dict(detail or {})
        super().__init__(f"{self.code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


class FactorVersionImmutable(FactorVersionError):
    code = "FACTOR_VERSION_IMMUTABLE"


class FactorVersionStaging(FactorVersionError):
    code = "FACTOR_VERSION_STAGING"


class FactorNotFound(FactorVersionError):
    code = "FACTOR_NOT_FOUND"


class FactorPinned(FactorVersionError):
    code = "FACTOR_STATE_CHANGED"


@dataclass(frozen=True)
class FactorVersion:
    factor_name: str
    version: int
    source: str
    spec: dict[str, Any]
    status: str
    dsl_hash: str
    input_fields: tuple[str, ...]
    lookback_days: int
    known_defect: bool
    last_editor: str
    created_by: str
    created_at: datetime | None = None

    @property
    def loadable(self) -> bool:
        return self.status in _LOADABLE_STATUSES


_known_cache: frozenset[str] | None = None


def _clear_known_cache() -> None:
    global _known_cache
    _known_cache = None


def _definition(spec: FactorSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "category": spec.category,
        "func_name": spec.func_name,
        "display_name": spec.display_name,
        "description": spec.description,
        "params": spec.params,
        "preprocess": spec.preprocess,
        "metadata": spec.metadata,
    }


def _immutable_core(definition: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "category": definition.get("category"),
        "func_name": definition.get("func_name"),
        "params": definition.get("params") or {},
        "preprocess": definition.get("preprocess") or [],
    }


def _load_spec(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return json.loads(value)
    return dict(value or {})


def _input_fields(spec: FactorSpec, override: Iterable[str] | None) -> tuple[str, ...]:
    if override is not None:
        return tuple(str(item) for item in override)
    metadata = spec.metadata or {}
    return tuple(str(item) for item in metadata.get("input_fields") or [])


def _lookback_days(spec: FactorSpec, override: int | None) -> int:
    if override is not None:
        return int(override)
    metadata = spec.metadata or {}
    return int(metadata.get("lookback_days") or 0)


def _sync_registry_pointer(conn: Connection, spec: FactorSpec, *, source: str) -> None:
    source_type = "ai" if source == "ai" else "manual"
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO factor_registry
              (name, category, func_name, display_name, description,
               params, preprocess, version, status, metadata, source_type)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, %s)
            ON CONFLICT (name) DO UPDATE SET
              category = EXCLUDED.category,
              func_name = EXCLUDED.func_name,
              display_name = EXCLUDED.display_name,
              description = EXCLUDED.description,
              params = EXCLUDED.params,
              preprocess = EXCLUDED.preprocess,
              version = EXCLUDED.version,
              metadata = EXCLUDED.metadata,
              source_type = EXCLUDED.source_type
            """,
            (
                spec.name,
                spec.category,
                spec.func_name,
                spec.display_name,
                spec.description,
                json.dumps(spec.params),
                json.dumps(spec.preprocess),
                spec.version,
                json.dumps(spec.metadata, ensure_ascii=False),
                source_type,
            ),
        )


def register_factor_version(
    conn: Connection,
    spec: FactorSpec,
    *,
    source: str = "manual",
    status: str = "active",
    created_by: str = "system",
    last_editor: str | None = None,
    input_fields: Iterable[str] | None = None,
    lookback_days: int | None = None,
    known_defect: bool = False,
    mark_previous_defect: bool = False,
) -> int:
    """注册一个不可变因子版本，并在 active 时同步 registry 指针。"""
    if status not in FACTOR_STATUSES:
        raise FactorVersionError(f"非法状态：{status}", {"status": status})
    if source not in SOURCE_TYPES:
        raise FactorVersionError(f"非法来源：{source}", {"source": source})
    editor = last_editor or source
    if editor not in LAST_EDITORS:
        raise FactorVersionError(f"非法 last_editor：{editor}", {"last_editor": editor})
    if spec.version < 1:
        raise FactorVersionError("版本号必须为正整数", {"version": spec.version})

    definition = _definition(spec)
    dsl_hash = compute_dict_hash(definition)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT spec, status, known_defect FROM factor_version "
            "WHERE factor_name = %s AND version = %s",
            (spec.name, spec.version),
        )
        existing = cur.fetchone()
        if existing is not None:
            old_spec = _load_spec(existing[0])
            if _immutable_core(old_spec) != _immutable_core(definition):
                raise FactorVersionImmutable(
                    f"{spec.name} v{spec.version} 定义不可原地修改，请发新版本",
                    {"factor_name": spec.name, "version": spec.version},
                )
            new_status = status
            new_defect = bool(existing[2]) or known_defect
            merged = {
                **old_spec,
                "name": definition["name"],
                "display_name": definition.get("display_name", ""),
                "description": definition.get("description", ""),
                "metadata": definition.get("metadata") or {},
            }
            if new_status == "active":
                cur.execute(
                    "UPDATE factor_version SET status = 'deprecated' "
                    "WHERE factor_name = %s AND version <> %s AND status = 'active'",
                    (spec.name, spec.version),
                )
            cur.execute(
                "UPDATE factor_version SET status = %s, known_defect = %s, last_editor = %s, "
                "spec = %s, dsl_hash = %s "
                "WHERE factor_name = %s AND version = %s",
                (
                    new_status,
                    new_defect,
                    editor,
                    Jsonb(merged),
                    compute_dict_hash(merged),
                    spec.name,
                    spec.version,
                ),
            )
            if new_status == "active":
                _sync_registry_pointer(conn, spec, source=source)
            _clear_known_cache()
            return spec.version

        cur.execute(
            """
            INSERT INTO factor_version
              (factor_name, version, source, spec, dsl_hash, input_fields,
               lookback_days, status, last_editor, known_defect, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                spec.name,
                spec.version,
                source,
                Jsonb(definition),
                dsl_hash,
                list(_input_fields(spec, input_fields)),
                _lookback_days(spec, lookback_days),
                status,
                editor,
                known_defect,
                created_by,
            ),
        )
        if status == "active":
            cur.execute(
                "UPDATE factor_version SET status = 'deprecated' "
                "WHERE factor_name = %s AND version <> %s AND status = 'active'",
                (spec.name, spec.version),
            )
            _sync_registry_pointer(conn, spec, source=source)
            if mark_previous_defect:
                cur.execute(
                    "UPDATE factor_version SET known_defect = true "
                    "WHERE factor_name = %s AND version = ("
                    "  SELECT max(version) FROM factor_version "
                    "  WHERE factor_name = %s AND status = 'deprecated' AND version < %s"
                    ")",
                    (spec.name, spec.name, spec.version),
                )
    _clear_known_cache()
    return spec.version


def _row_to_version(row: tuple[Any, ...]) -> FactorVersion:
    return FactorVersion(
        factor_name=str(row[0]),
        version=int(row[1]),
        source=str(row[2]),
        spec=_load_spec(row[3]),
        dsl_hash=str(row[4]),
        input_fields=tuple(row[5] or ()),
        lookback_days=int(row[6] or 0),
        status=str(row[7]),
        known_defect=bool(row[8]),
        last_editor=str(row[9]),
        created_by=str(row[10]),
        created_at=row[11],
    )


def get_factor_version(
    conn: Connection,
    name: str,
    version: int,
    *,
    allow_staging: bool = False,
) -> FactorVersion:
    """按版本读取定义；staging 仅预演可读，否则报 FACTOR_VERSION_STAGING。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT factor_name, version, source, spec, dsl_hash, input_fields, "
            "lookback_days, status, known_defect, last_editor, created_by, created_at "
            "FROM factor_version WHERE factor_name = %s AND version = %s",
            (name, version),
        )
        row = cur.fetchone()
        if row is not None:
            result = _row_to_version(row)
            if result.status == "staging" and not allow_staging:
                raise FactorVersionStaging(
                    f"{name} v{version} 处于 staging，线上解析禁止使用",
                    {"factor_name": name, "version": version},
                )
            return result

        cur.execute(
            "SELECT name, category, func_name, params, preprocess, version, status, "
            "display_name, description, COALESCE(metadata, '{}'::jsonb) "
            "FROM factor_registry WHERE name = %s",
            (name,),
        )
        legacy = cur.fetchone()
    if legacy is None or int(legacy[5]) != version:
        raise FactorNotFound(
            f"因子版本不存在：{name} v{version}", {"factor_name": name, "version": version}
        )
    status = "staging" if legacy[6] == "review" else str(legacy[6])
    if status == "staging" and not allow_staging:
        raise FactorVersionStaging(
            f"{name} v{version} 处于预演状态，线上解析禁止使用",
            {"factor_name": name, "version": version},
        )
    spec = {
        "name": legacy[0],
        "category": legacy[1],
        "func_name": legacy[2],
        "params": legacy[3],
        "preprocess": legacy[4],
        "version": legacy[5],
        "display_name": legacy[7],
        "description": legacy[8],
        "metadata": legacy[9],
    }
    return FactorVersion(
        factor_name=str(legacy[0]),
        version=int(legacy[5]),
        source="manual",
        spec=_load_spec(spec),
        dsl_hash=compute_dict_hash(_load_spec(spec)),
        input_fields=tuple((legacy[9] or {}).get("input_fields") or []),
        lookback_days=int((legacy[9] or {}).get("lookback_days") or 0),
        status=status,
        known_defect=False,
        last_editor="manual",
        created_by="system",
    )


def resolve_known_factors(
    conn: Connection | None = None,
    *,
    loader: Callable[[], Iterable[str]] | None = None,
    include_staging: bool = False,
) -> frozenset[str]:
    """解析可识别因子名；可注入 loader，新增版本后自动失效缓存。"""
    global _known_cache
    if loader is not None:
        return frozenset(str(name) for name in loader())
    if _known_cache is not None and not include_staging:
        return _known_cache

    names: set[str] = set()
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('factor_version')")
            has_versions = require_row(cur.fetchone())[0] is not None
            if has_versions:
                statuses = FACTOR_STATUSES if include_staging else _LOADABLE_STATUSES
                cur.execute(
                    "SELECT DISTINCT factor_name FROM factor_version WHERE status = ANY(%s)",
                    (list(statuses),),
                )
                names.update(str(row[0]) for row in cur.fetchall())
            cur.execute("SELECT name FROM factor_registry")
            names.update(str(row[0]) for row in cur.fetchall())
    else:
        from quant.strategy.config import known_factor_names

        names.update(known_factor_names())
    if not include_staging:
        _known_cache = frozenset(names)
    return frozenset(names)


def cache_clear() -> None:
    _clear_known_cache()


resolve_known_factors.cache_clear = _clear_known_cache  # type: ignore[attr-defined]


def set_known_defect(
    conn: Connection, factor_name: str, version: int, *, known_defect: bool = True
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE factor_version SET known_defect = %s WHERE factor_name = %s AND version = %s",
            (known_defect, factor_name, version),
        )


def ensure_ai_reference_allowed(
    conn: Connection,
    factor_names: Iterable[str],
    *,
    source_type: str = "ai",
    existing_versions: Mapping[str, int] | None = None,
) -> None:
    """pin 因子禁止 AI 新增引用；已在血缘中的存量引用不受影响。"""
    if source_type != "ai":
        return
    names = sorted({str(name) for name in factor_names})
    if not names:
        return
    existing = set((existing_versions or {}).keys())
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name FROM factor_registry WHERE pinned AND name = ANY(%s)",
            (names,),
        )
        pinned = {str(row[0]) for row in cur.fetchall()}
    blocked = sorted(pinned - existing)
    if blocked:
        raise FactorPinned(
            f"因子已 pin，AI 不得新增引用：{', '.join(blocked)}",
            {"pinned": blocked},
        )
