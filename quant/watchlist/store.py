"""自选股多分组存储；同一股票可同时属于多个分组。

2026-11 起分组带 owner_id（个人数据隔离）。owner_id=None 表示系统/存量口径
（库中 owner_id IS NULL 的行），脚本与测试沿用旧参数即可。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from psycopg.connection import Connection

from quant.core.db import require_row

DEFAULT_GROUP_NAME = "默认分组"


def default_group_id(conn: Connection, owner_id: int | None = None) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT group_id FROM watchlist_group "
            "WHERE owner_id IS NOT DISTINCT FROM %s AND is_default "
            "ORDER BY group_id LIMIT 1",
            (owner_id,),
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                "INSERT INTO watchlist_group (name, is_default, owner_id) "
                "VALUES (%s, true, %s) RETURNING group_id",
                (DEFAULT_GROUP_NAME, owner_id),
            )
            row = cur.fetchone()
    if row is None:
        raise RuntimeError("默认自选分组初始化失败")
    return int(row[0])


def _group_id(conn: Connection, group_id: int | None, owner_id: int | None = None) -> int:
    if group_id is None:
        return default_group_id(conn, owner_id)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT group_id FROM watchlist_group "
            "WHERE group_id = %s AND owner_id IS NOT DISTINCT FROM %s",
            (group_id, owner_id),
        )
        row = cur.fetchone()
    if row is None:
        raise ValueError(f"自选分组不存在：{group_id}")
    return int(group_id)


def list_groups(conn: Connection, owner_id: int | None = None) -> list[dict[str, Any]]:
    default_group_id(conn, owner_id)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT g.group_id, g.name, g.is_default, g.created_at, count(w.symbol)
            FROM watchlist_group g
            LEFT JOIN watchlist_item w ON w.group_id = g.group_id
            WHERE g.owner_id IS NOT DISTINCT FROM %s
            GROUP BY g.group_id, g.name, g.is_default, g.created_at
            ORDER BY g.is_default DESC, g.created_at, g.group_id
            """,
            (owner_id,),
        )
        rows = cur.fetchall()
    return [
        {
            "group_id": int(row[0]),
            "name": str(row[1]),
            "is_default": bool(row[2]),
            "created_at": _iso(row[3]),
            "item_count": int(row[4]),
        }
        for row in rows
    ]


def create_group(
    conn: Connection,
    name: str,
    owner_id: int | None = None,
) -> dict[str, Any]:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("分组名称不能为空")
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO watchlist_group (name, owner_id) VALUES (%s, %s) "
            "RETURNING group_id, created_at",
            (cleaned, owner_id),
        )
        row = cur.fetchone()
    if row is None:
        raise RuntimeError("自选分组创建失败")
    return {
        "group_id": int(row[0]),
        "name": cleaned,
        "is_default": False,
        "created_at": _iso(row[1]),
        "item_count": 0,
    }


def rename_group(
    conn: Connection,
    group_id: int,
    name: str,
    owner_id: int | None = None,
) -> dict[str, Any]:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("分组名称不能为空")
    with conn.cursor() as cur:
        cur.execute(
            "SELECT is_default FROM watchlist_group "
            "WHERE group_id = %s AND owner_id IS NOT DISTINCT FROM %s",
            (group_id, owner_id),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"自选分组不存在：{group_id}")
        if row[0]:
            raise ValueError("默认分组不可重命名")
        cur.execute(
            "UPDATE watchlist_group SET name = %s WHERE group_id = %s",
            (cleaned, group_id),
        )
    return next(item for item in list_groups(conn, owner_id) if item["group_id"] == group_id)


def delete_group(
    conn: Connection,
    group_id: int,
    action: str = "move",
    owner_id: int | None = None,
) -> dict[str, Any]:
    if action not in {"move", "remove"}:
        raise ValueError("删除分组 action 仅支持 move/remove")
    with conn.cursor() as cur:
        cur.execute(
            "SELECT is_default FROM watchlist_group "
            "WHERE group_id = %s AND owner_id IS NOT DISTINCT FROM %s",
            (group_id, owner_id),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"自选分组不存在：{group_id}")
        if row[0]:
            raise ValueError("默认分组不可删除")
        moved = 0
        if action == "move":
            target = default_group_id(conn, owner_id)
            cur.execute(
                """
                INSERT INTO watchlist_item (group_id, symbol, note, created_at, updated_at)
                SELECT %s, symbol, note, created_at, updated_at FROM watchlist_item
                WHERE group_id = %s
                ON CONFLICT (group_id, symbol) DO NOTHING
                """,
                (target, group_id),
            )
            moved = int(cur.rowcount)
        cur.execute("DELETE FROM watchlist_group WHERE group_id = %s", (group_id,))
    return {"group_id": int(group_id), "deleted": True, "action": action, "moved": moved}


def membership(
    conn: Connection,
    symbol: str,
    owner_id: int | None = None,
) -> list[dict[str, Any]]:
    default_group_id(conn, owner_id)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT g.group_id, g.name, g.is_default, w.note, w.created_at, w.updated_at
            FROM watchlist_group g
            LEFT JOIN watchlist_item w ON w.group_id = g.group_id AND w.symbol = %s
            WHERE g.owner_id IS NOT DISTINCT FROM %s
            ORDER BY g.is_default DESC, g.created_at, g.group_id
            """,
            (symbol, owner_id),
        )
        rows = cur.fetchall()
    return [
        {
            "group_id": int(row[0]),
            "name": str(row[1]),
            "is_default": bool(row[2]),
            "added": row[3] is not None or row[4] is not None,
            "note": row[3],
            "created_at": _iso(row[4]),
            "updated_at": _iso(row[5]),
        }
        for row in rows
    ]


def list_items(
    conn: Connection,
    group_id: int | None = None,
    owner_id: int | None = None,
) -> list[dict[str, Any]]:
    resolved = _group_id(conn, group_id, owner_id)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT w.symbol, s.name, s.board, w.note, w.created_at, w.updated_at,
                   g.group_id, g.name
            FROM watchlist_item w
            JOIN stock s USING (symbol)
            JOIN watchlist_group g ON g.group_id = w.group_id
            WHERE w.group_id = %s
            ORDER BY w.created_at, w.symbol
            """,
            (resolved,),
        )
        rows = cur.fetchall()
    return [_item(row) for row in rows]


def get_item(
    conn: Connection,
    symbol: str,
    group_id: int | None = None,
    owner_id: int | None = None,
) -> dict[str, Any] | None:
    resolved = _group_id(conn, group_id, owner_id)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT w.symbol, s.name, s.board, w.note, w.created_at, w.updated_at,
                   g.group_id, g.name
            FROM watchlist_item w
            JOIN stock s USING (symbol)
            JOIN watchlist_group g ON g.group_id = w.group_id
            WHERE w.group_id = %s AND w.symbol = %s
            """,
            (resolved, symbol),
        )
        row = cur.fetchone()
    return _item(row) if row is not None else None


def add_item(
    conn: Connection,
    symbol: str,
    note: str | None = None,
    group_id: int | None = None,
    owner_id: int | None = None,
) -> dict[str, Any]:
    """添加或更新备注；`note=None` 保留旧备注，`note=""` 清空。"""
    resolved = _group_id(conn, group_id, owner_id)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO watchlist_item (group_id, symbol, note)
            VALUES (%s, %s, %s)
            ON CONFLICT (group_id, symbol) DO UPDATE SET
              note = CASE WHEN %s THEN EXCLUDED.note ELSE watchlist_item.note END,
              updated_at = now()
            RETURNING note, (xmax = 0) AS created
            """,
            (resolved, symbol, note, note is not None),
        )
        row = require_row(cur.fetchone())
    item = get_item(conn, symbol, resolved, owner_id) or {
        "symbol": symbol,
        "name": "",
        "board": None,
    }
    item["note"] = row[0]
    item["created"] = bool(row[1])
    return item


def add_many(
    conn: Connection,
    symbols: Sequence[str],
    group_id: int | None = None,
    owner_id: int | None = None,
) -> dict[str, list[str]]:
    """批量添加到指定分组，保持输入顺序且不覆盖备注。"""
    resolved = _group_id(conn, group_id, owner_id)
    ordered = list(dict.fromkeys(symbols))
    if not ordered:
        return {"added": [], "existing": []}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol FROM watchlist_item WHERE group_id = %s AND symbol = ANY(%s)",
            (resolved, ordered),
        )
        existing = {str(row[0]) for row in cur.fetchall()}
        missing = [symbol for symbol in ordered if symbol not in existing]
        if missing:
            cur.executemany(
                """
                INSERT INTO watchlist_item (group_id, symbol) VALUES (%s, %s)
                ON CONFLICT (group_id, symbol) DO NOTHING
                """,
                [(resolved, symbol) for symbol in missing],
            )
    return {
        "added": [symbol for symbol in ordered if symbol not in existing],
        "existing": [symbol for symbol in ordered if symbol in existing],
    }


def remove_item(
    conn: Connection,
    symbol: str,
    group_id: int | None = None,
    owner_id: int | None = None,
) -> bool:
    resolved = _group_id(conn, group_id, owner_id)
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM watchlist_item WHERE group_id = %s AND symbol = %s RETURNING 1",
            (resolved, symbol),
        )
        return cur.fetchone() is not None


def _item(row: Sequence[Any]) -> dict[str, Any]:
    return {
        "symbol": str(row[0]),
        "name": str(row[1] or ""),
        "board": row[2],
        "note": row[3],
        "created_at": _iso(row[4]),
        "updated_at": _iso(row[5]),
        "group_id": int(row[6]),
        "group_name": str(row[7]),
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


__all__ = [
    "DEFAULT_GROUP_NAME",
    "add_item",
    "add_many",
    "create_group",
    "default_group_id",
    "delete_group",
    "get_item",
    "list_groups",
    "list_items",
    "membership",
    "remove_item",
    "rename_group",
]
