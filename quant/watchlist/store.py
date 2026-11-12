"""自选股存储（票 66）：幂等增删 + 备注。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from psycopg.connection import Connection


def list_items(conn: Connection) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT w.symbol, s.name, s.board, w.note, w.created_at, w.updated_at
            FROM watchlist_item w
            JOIN stock s USING (symbol)
            ORDER BY w.created_at, w.symbol
            """
        )
        rows = cur.fetchall()
    return [
        {
            "symbol": str(row[0]),
            "name": str(row[1] or ""),
            "board": row[2],
            "note": row[3],
            "created_at": _iso(row[4]),
            "updated_at": _iso(row[5]),
        }
        for row in rows
    ]


def get_item(conn: Connection, symbol: str) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT w.symbol, s.name, s.board, w.note, w.created_at, w.updated_at
            FROM watchlist_item w
            JOIN stock s USING (symbol)
            WHERE w.symbol = %s
            """,
            (symbol,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "symbol": str(row[0]),
        "name": str(row[1] or ""),
        "board": row[2],
        "note": row[3],
        "created_at": _iso(row[4]),
        "updated_at": _iso(row[5]),
    }


def add_item(conn: Connection, symbol: str, note: str | None = None) -> dict[str, Any]:
    """添加或更新备注；`note=None` 保留旧备注，`note=""` 清空。返回 created 标记。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO watchlist_item (symbol, note)
            VALUES (%s, %s)
            ON CONFLICT (symbol) DO UPDATE SET
              note = CASE WHEN %s THEN EXCLUDED.note ELSE watchlist_item.note END,
              updated_at = now()
            RETURNING symbol, note, (xmax = 0) AS created
            """,
            (symbol, note, note is not None),
        )
        row = cur.fetchone()
    item = get_item(conn, symbol) or {"symbol": symbol, "name": "", "board": None}
    item["note"] = row[1]
    item["created"] = bool(row[2])
    return item


def add_many(conn: Connection, symbols: Sequence[str]) -> dict[str, list[str]]:
    """批量添加，保持输入顺序；已存在的进 existing，不覆盖备注。"""
    ordered = list(dict.fromkeys(symbols))
    if not ordered:
        return {"added": [], "existing": []}
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM watchlist_item WHERE symbol = ANY(%s)", (ordered,))
        existing = {str(row[0]) for row in cur.fetchall()}
        missing = [symbol for symbol in ordered if symbol not in existing]
        if missing:
            cur.executemany(
                "INSERT INTO watchlist_item (symbol) VALUES (%s) ON CONFLICT (symbol) DO NOTHING",
                [(symbol,) for symbol in missing],
            )
    return {
        "added": [symbol for symbol in ordered if symbol not in existing],
        "existing": [symbol for symbol in ordered if symbol in existing],
    }


def remove_item(conn: Connection, symbol: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM watchlist_item WHERE symbol = %s RETURNING 1", (symbol,))
        return cur.fetchone() is not None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


__all__ = ["add_item", "add_many", "get_item", "list_items", "remove_item"]
