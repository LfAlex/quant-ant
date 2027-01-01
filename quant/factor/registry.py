"""factor_registry PG 表读写。

规格：详细设计 §6.1 — 函数式注册，func_name ↔ params ↔ preprocess ↔ version。
"""

from __future__ import annotations

import importlib
import json
from dataclasses import dataclass, field
from typing import Any

from psycopg.connection import Connection

CATEGORY_TECH = "tech"
"""量价/技术类因子：当日无 bar 却有值即缺陷（票 54 的判据按类别分，基本面 carry-forward 合法）。"""


@dataclass
class FactorSpec:
    """因子注册规格。"""

    name: str
    category: str  # tech/fundamental/capital/alt
    func_name: str  # quant.factor.factors.<func>
    display_name: str
    description: str
    params: dict[str, Any] = field(default_factory=dict)
    preprocess: list[str] = field(default_factory=list)
    version: int = 1
    status: str = "active"
    metadata: dict[str, Any] = field(default_factory=dict)


def register_factor(conn: Connection, spec: FactorSpec) -> int:
    """注册因子到 PG，返回 factor_id。

    同名因子已存在时：比较 params/preprocess/func_name，
    有变化则 version 自增；仅展示元数据变化不升版本；
    完全一致则返回已有 id。
    status 只在新建时取 spec.status，之后归生命周期模块管，bootstrap 不覆写。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT factor_id, params, preprocess, func_name, version, category, "
            "       display_name, description, COALESCE(metadata, '{}'::jsonb) "
            "FROM factor_registry WHERE name = %s",
            (spec.name,),
        )
        existing = cur.fetchone()

        if existing is not None:
            (
                old_id,
                old_params,
                old_preprocess,
                old_func,
                old_version,
                old_category,
                old_display_name,
                old_description,
                old_metadata,
            ) = existing
            old_params_dict = old_params if isinstance(old_params, dict) else json.loads(old_params)
            old_preprocess_list = (
                old_preprocess if isinstance(old_preprocess, list) else json.loads(old_preprocess)
            )
            old_metadata_dict = (
                old_metadata if isinstance(old_metadata, dict) else json.loads(old_metadata)
            )

            defined_changed = (
                old_params_dict != spec.params
                or old_preprocess_list != spec.preprocess
                or old_func != spec.func_name
            )
            meta_changed = (
                old_category != spec.category
                or old_display_name != spec.display_name
                or old_description != spec.description
                or old_metadata_dict != spec.metadata
            )
            if not defined_changed and not meta_changed:
                return old_id

            new_version = old_version + 1 if defined_changed else old_version
            cur.execute(
                """
                UPDATE factor_registry
                SET params = %s, preprocess = %s, func_name = %s,
                    version = %s, category = %s, display_name = %s,
                    description = %s, metadata = %s
                WHERE factor_id = %s
                RETURNING factor_id
                """,
                (
                    json.dumps(spec.params),
                    json.dumps(spec.preprocess),
                    spec.func_name,
                    new_version,
                    spec.category,
                    spec.display_name,
                    spec.description,
                    json.dumps(spec.metadata, ensure_ascii=False),
                    old_id,
                ),
            )
            row = cur.fetchone()
            return row[0] if row else old_id

        cur.execute(
            """
            INSERT INTO factor_registry
              (name, category, func_name, display_name, description,
               params, preprocess, version, status, metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING factor_id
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
                spec.status,
                json.dumps(spec.metadata, ensure_ascii=False),
            ),
        )
        row = cur.fetchone()
        return row[0] if row else -1


def get_factor_spec(conn: Connection, factor_id: int) -> FactorSpec | None:
    """按 factor_id 查询因子规格。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name, category, func_name, params, preprocess, version, status, "
            "       display_name, description, COALESCE(metadata, '{}'::jsonb) "
            "FROM factor_registry WHERE factor_id = %s",
            (factor_id,),
        )
        row = cur.fetchone()

    if row is None:
        return None

    params = row[3] if isinstance(row[3], dict) else json.loads(row[3])
    preprocess = row[4] if isinstance(row[4], list) else json.loads(row[4])

    return FactorSpec(
        name=row[0],
        category=row[1],
        func_name=row[2],
        display_name=row[7],
        description=row[8],
        params=params,
        preprocess=preprocess,
        version=row[5],
        status=row[6],
        metadata=_as_dict(row[9]),
    )


def get_factor_by_name(conn: Connection, name: str) -> FactorSpec | None:
    """按因子名查询。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT factor_id, name, category, func_name, params, preprocess, version, status, "
            "       display_name, description, COALESCE(metadata, '{}'::jsonb) "
            "FROM factor_registry WHERE name = %s",
            (name,),
        )
        row = cur.fetchone()

    if row is None:
        return None

    params = row[4] if isinstance(row[4], dict) else json.loads(row[4])
    preprocess = row[5] if isinstance(row[5], list) else json.loads(row[5])

    return FactorSpec(
        name=row[1],
        category=row[2],
        func_name=row[3],
        display_name=row[8],
        description=row[9],
        params=params,
        preprocess=preprocess,
        version=row[6],
        status=row[7],
        metadata=_as_dict(row[10]),
    )


def list_factors(conn: Connection, category: str | None = None) -> list[FactorSpec]:
    """列出所有注册因子。"""
    with conn.cursor() as cur:
        if category:
            cur.execute(
                "SELECT name, category, func_name, params, preprocess, version, status, "
                "       display_name, description, COALESCE(metadata, '{}'::jsonb) "
                "FROM factor_registry WHERE category = %s ORDER BY name",
                (category,),
            )
        else:
            cur.execute(
                "SELECT name, category, func_name, params, preprocess, version, status, "
                "       display_name, description, COALESCE(metadata, '{}'::jsonb) "
                "FROM factor_registry ORDER BY name"
            )
        rows = cur.fetchall()

    specs = []
    for row in rows:
        params = row[3] if isinstance(row[3], dict) else json.loads(row[3])
        preprocess = row[4] if isinstance(row[4], list) else json.loads(row[4])
        specs.append(
            FactorSpec(
                name=row[0],
                category=row[1],
                func_name=row[2],
                display_name=row[7],
                description=row[8],
                params=params,
                preprocess=preprocess,
                version=row[5],
                status=row[6],
                metadata=_as_dict(row[9]),
            )
        )
    return specs


def factor_names_by_coverage_class(
    conn: Connection,
    coverage_class: str,
    *,
    status: str | None = "active",
) -> list[str]:
    """按 metadata->>'coverage_class' 查因子名（新鲜度按类别豁免厚度门禁）。"""
    sql = "SELECT name FROM factor_registry WHERE metadata->>'coverage_class' = %s"
    args: list[object] = [coverage_class]
    if status is not None:
        sql += " AND status = %s"
        args.append(status)
    sql += " ORDER BY name"
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return [str(row[0]) for row in cur.fetchall()]


def _as_dict(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    if not isinstance(value, (str, bytes, bytearray)):
        raise TypeError("因子元数据必须是 JSON 对象")
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError("因子元数据必须是 JSON 对象")
    return parsed


def load_factor_spec(spec: FactorSpec) -> FactorSpec:
    """读取函数上挂载的定义（代码为准）；DB 行同样存 metadata，供 SQL 侧按 coverage_class 查询。"""
    module_path, _, func_attr = spec.func_name.rpartition(".")
    if not module_path:
        return spec
    module = importlib.import_module(module_path)
    func = getattr(module, func_attr, None)
    attached = getattr(func, "_factor_spec", None)
    return attached if isinstance(attached, FactorSpec) else spec


def retire_factor(conn: Connection, name: str) -> bool:
    """将因子状态设为 retired。"""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE factor_registry SET status = 'retired' WHERE name = %s",
            (name,),
        )
        return cur.rowcount > 0
