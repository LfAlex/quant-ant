"""研究档案与笔记（P2-7）。

档案按内容哈希去重归档：同一份决策报告重复保存只留一行；笔记是自由文本，
可挂标签并关联档案 / 交易日 / 策略 / 个股。表缺失时读接口返回空集合，
写接口由调用方判定（API 部署必先跑迁移）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Any, LiteralString

from psycopg.connection import Connection
from psycopg.rows import dict_row

from quant.core.db import require_row

ARCHIVE_TYPES = {
    "decision": "决策报告",
    "strategy": "策略版本",
    "backtest": "回测报告",
    "signal": "信号日",
    "stock": "个股快照",
}

_NOTE_FIELDS: tuple[LiteralString, ...] = (
    "title",
    "body",
    "tags",
    "archive_id",
    "trade_date",
    "strategy_id",
    "symbol",
)


def _table_exists(conn: Connection, name: str) -> bool:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s)", (name,))
            row = cur.fetchone()
    except Exception:  # noqa: BLE001 - 表缺失与连接错误都按未部署处理
        return False
    return bool(row and row[0] is not None)


def _content_hash(payload: dict[str, Any]) -> str:
    body = {key: value for key, value in payload.items() if key != "generated_at"}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _dedupe_key(
    archive_type: str,
    trade_date: date | None,
    strategy_id: int | None,
    symbol: str | None,
    content_hash: str,
) -> str:
    return "|".join(
        (
            archive_type,
            trade_date.isoformat() if trade_date else "-",
            str(strategy_id or 0),
            symbol or "-",
            content_hash,
        )
    )


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, date) else value


def _archive_item(row: dict[str, Any], *, with_payload: bool = False) -> dict[str, Any]:
    item = {
        "archive_id": int(row["archive_id"]),
        "archive_type": str(row["archive_type"]),
        "type_label": ARCHIVE_TYPES.get(str(row["archive_type"]), str(row["archive_type"])),
        "trade_date": _iso(row.get("trade_date")),
        "strategy_id": int(row["strategy_id"]) if row.get("strategy_id") is not None else None,
        "symbol": row.get("symbol"),
        "title": str(row["title"]),
        "summary": str(row.get("summary") or ""),
        "content_hash": str(row["content_hash"]),
        "code_version": row.get("code_version"),
        "archived_at": row.get("archived_at"),
    }
    if with_payload:
        item["payload"] = row.get("payload")
    return item


def _note_row(row: dict[str, Any]) -> dict[str, Any]:
    body = str(row.get("body") or "")
    stripped = body.strip()
    excerpt = stripped.splitlines()[0][:120] if stripped else ""
    return {
        "note_id": int(row["note_id"]),
        "title": str(row["title"]),
        "body": body,
        "excerpt": excerpt,
        "tags": list(row.get("tags") or []),
        "archive_id": int(row["archive_id"]) if row.get("archive_id") is not None else None,
        "trade_date": _iso(row.get("trade_date")),
        "strategy_id": int(row["strategy_id"]) if row.get("strategy_id") is not None else None,
        "symbol": row.get("symbol"),
        "stock_name": row.get("stock_name"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _normalize_tags(tags: list[str] | None) -> list[str]:
    seen: dict[str, None] = {}
    for tag in tags or []:
        value = str(tag).strip()
        if value:
            seen.setdefault(value[:32], None)
    return list(seen)


def _stock_name(conn: Connection, symbol: str | None) -> str | None:
    if not symbol or not _table_exists(conn, "stock"):
        return None
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM stock WHERE symbol = %s", (symbol,))
        row = cur.fetchone()
    return str(row[0]) if row and row[0] else None


def archive_payload(
    conn: Connection,
    *,
    archive_type: str,
    title: str,
    payload: dict[str, Any],
    summary: str = "",
    trade_date: date | None = None,
    strategy_id: int | None = None,
    symbol: str | None = None,
    content_hash: str | None = None,
    code_version: str | None = None,
) -> tuple[dict[str, Any], bool] | None:
    """按内容哈希幂等归档；表未部署时返回 None（不阻塞主链路）。"""
    if archive_type not in ARCHIVE_TYPES:
        raise ValueError(f"未知档案类型：{archive_type}")
    if not _table_exists(conn, "research_archive"):
        return None
    digest = content_hash or _content_hash(payload)
    key = _dedupe_key(archive_type, trade_date, strategy_id, symbol, digest)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO research_archive
              (archive_type, trade_date, strategy_id, symbol, title, summary,
               payload, content_hash, dedupe_key, code_version)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (dedupe_key) DO NOTHING
            RETURNING *
            """,
            (
                archive_type,
                trade_date,
                strategy_id,
                symbol,
                title[:200],
                summary,
                json.dumps(payload, ensure_ascii=False, default=str),
                digest,
                key,
                code_version,
            ),
        )
        row = cur.fetchone()
        created = row is not None
        if row is None:
            cur.execute("SELECT * FROM research_archive WHERE dedupe_key = %s", (key,))
            row = cur.fetchone()
    return _archive_item(require_row(row)), created


def archive_decision(
    conn: Connection, payload: dict[str, Any]
) -> tuple[dict[str, Any], bool] | None:
    """决策报告自动归档：摘要带结论分布，方便档案列表一眼分辨。"""
    trade_date = date.fromisoformat(str(payload["trade_date"]))
    cards = payload.get("cards") or []
    counts: dict[str, int] = {}
    for card in cards:
        conclusion = str(card.get("conclusion") or "未定")
        counts[conclusion] = counts.get(conclusion, 0) + 1
    parts = [f"个股卡 {len(cards)} 张"]
    parts.extend(f"{name} {count}" for name, count in counts.items())
    strategies = payload.get("strategies") or []
    if strategies:
        parts.append(f"策略 {len(strategies)} 个")
    return archive_payload(
        conn,
        archive_type="decision",
        title=f"{trade_date.isoformat()} 决策报告",
        summary=" · ".join(parts),
        payload=payload,
        trade_date=trade_date,
    )


def archive_current_decision(
    conn: Connection, trade_date: date
) -> tuple[dict[str, Any], bool] | None:
    """把库里已生成的决策报告补归档；没有报告时返回 None。"""
    if not _table_exists(conn, "decision_report"):
        return None
    with conn.cursor() as cur:
        cur.execute("SELECT payload FROM decision_report WHERE trade_date = %s", (trade_date,))
        row = cur.fetchone()
    if row is None:
        return None
    payload = row[0]
    if isinstance(payload, str):
        payload = json.loads(payload)
    return archive_decision(conn, payload)


def list_archives(
    conn: Connection,
    *,
    archive_type: str | None = None,
    symbol: str | None = None,
    strategy_id: int | None = None,
    q: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not _table_exists(conn, "research_archive"):
        return {"items": [], "count": 0, "types": ARCHIVE_TYPES}
    clauses: list[LiteralString] = []
    params: list[Any] = []
    if archive_type:
        clauses.append("archive_type = %s")
        params.append(archive_type)
    if symbol:
        clauses.append("symbol = %s")
        params.append(symbol)
    if strategy_id is not None:
        clauses.append("strategy_id = %s")
        params.append(strategy_id)
    if q:
        clauses.append("(title ILIKE %s OR summary ILIKE %s)")
        like = f"%{q}%"
        params.extend((like, like))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT archive_id, archive_type, trade_date, strategy_id, symbol, title,
                   summary, content_hash, code_version, archived_at
            FROM research_archive {where}
            ORDER BY archived_at DESC, archive_id DESC
            LIMIT %s
            """,  # noqa: S608 - 条件均为白名单拼接
            (*params, int(limit)),
        )
        rows = cur.fetchall()
    items = [_archive_item(dict(row)) for row in rows]
    return {"items": items, "count": len(items), "types": ARCHIVE_TYPES}


def get_archive(conn: Connection, archive_id: int) -> dict[str, Any] | None:
    if not _table_exists(conn, "research_archive"):
        return None
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM research_archive WHERE archive_id = %s", (archive_id,))
        row = cur.fetchone()
        if row is None:
            return None
        cur.execute(
            "SELECT note_id, title, tags, updated_at FROM research_note "
            "WHERE archive_id = %s ORDER BY updated_at DESC",
            (archive_id,),
        )
        notes = cur.fetchall()
    item = _archive_item(dict(row), with_payload=True)
    item["notes"] = [
        {
            "note_id": int(note["note_id"]),
            "title": str(note["title"]),
            "tags": list(note.get("tags") or []),
            "updated_at": note.get("updated_at"),
        }
        for note in notes
    ]
    return item


def list_notes(
    conn: Connection,
    *,
    q: str | None = None,
    tag: str | None = None,
    symbol: str | None = None,
    archive_id: int | None = None,
    limit: int = 100,
    owner_id: int | None = None,
) -> dict[str, Any]:
    if not _table_exists(conn, "research_note"):
        return {"items": [], "count": 0}
    clauses: list[LiteralString] = []
    params: list[Any] = []
    # owner_id=None 表示系统口径（超管/脚本），按全部归属查看。
    if owner_id is not None:
        clauses.append("owner_id = %s")
        params.append(owner_id)
    if q:
        like = f"%{q}%"
        clauses.append("(title ILIKE %s OR body ILIKE %s)")
        params.extend((like, like))
    if tag:
        clauses.append("tags @> ARRAY[%s]::text[]")
        params.append(tag)
    if symbol:
        clauses.append("symbol = %s")
        params.append(symbol)
    if archive_id is not None:
        clauses.append("archive_id = %s")
        params.append(archive_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT * FROM research_note {where} ORDER BY updated_at DESC LIMIT %s",  # noqa: S608
            (*params, int(limit)),
        )
        rows = cur.fetchall()
    items = [_note_row(dict(row)) for row in rows]
    return {"items": items, "count": len(items), "tags": _all_tags(conn, owner_id)}


def _all_tags(conn: Connection, owner_id: int | None = None) -> list[str]:
    clause = "WHERE owner_id = %s " if owner_id is not None else ""
    params: tuple[Any, ...] = (owner_id,) if owner_id is not None else ()
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT tag, count(*) AS n FROM research_note, unnest(tags) AS tag "
            f"{clause}GROUP BY tag ORDER BY n DESC, tag LIMIT 50",
            params,
        )
        return [str(row[0]) for row in cur.fetchall()]


def get_note(
    conn: Connection,
    note_id: int,
    owner_id: int | None = None,
) -> dict[str, Any] | None:
    if not _table_exists(conn, "research_note"):
        return None
    clause = " AND owner_id = %s" if owner_id is not None else ""
    params: tuple[Any, ...] = (note_id, owner_id) if owner_id is not None else (note_id,)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT * FROM research_note WHERE note_id = %s{clause}",
            params,
        )
        row = cur.fetchone()
    return _note_row(dict(require_row(row))) if row is not None else None


def _link_from_archive(
    conn: Connection, archive_id: int
) -> tuple[date | None, int | None, str | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT trade_date, strategy_id, symbol FROM research_archive WHERE archive_id = %s",
            (archive_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise ValueError(f"档案 {archive_id} 不存在")
    return row[0], row[1], row[2]


def create_note(
    conn: Connection,
    *,
    title: str,
    body: str = "",
    tags: list[str] | None = None,
    archive_id: int | None = None,
    trade_date: date | None = None,
    strategy_id: int | None = None,
    symbol: str | None = None,
    owner_id: int | None = None,
) -> dict[str, Any]:
    clean_title = (title or "").strip()
    if not clean_title:
        raise ValueError("笔记标题不能为空")
    if archive_id is not None:
        link_date, link_strategy, link_symbol = _link_from_archive(conn, archive_id)
        trade_date = trade_date or link_date
        strategy_id = strategy_id if strategy_id is not None else link_strategy
        symbol = symbol or link_symbol
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO research_note
              (title, body, tags, archive_id, trade_date, strategy_id, symbol, stock_name,
               owner_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                clean_title[:200],
                body or "",
                _normalize_tags(tags),
                archive_id,
                trade_date,
                strategy_id,
                symbol,
                _stock_name(conn, symbol),
                owner_id,
            ),
        )
        row = cur.fetchone()
    return _note_row(dict(require_row(row)))


def update_note(
    conn: Connection,
    note_id: int,
    updates: dict[str, Any],
    owner_id: int | None = None,
) -> dict[str, Any] | None:
    payload: dict[LiteralString, Any] = {
        key: updates[key] for key in _NOTE_FIELDS if key in updates
    }
    if "title" in payload:
        payload["title"] = str(payload["title"] or "").strip()[:200]
        if not payload["title"]:
            raise ValueError("笔记标题不能为空")
    if "tags" in payload:
        payload["tags"] = _normalize_tags(payload["tags"])
    if not payload:
        return get_note(conn, note_id, owner_id)
    if payload.get("archive_id") is not None:
        link_date, link_strategy, link_symbol = _link_from_archive(conn, int(payload["archive_id"]))
        if payload.get("trade_date") is None:
            payload["trade_date"] = link_date
        if payload.get("strategy_id") is None:
            payload["strategy_id"] = link_strategy
        if payload.get("symbol") is None:
            payload["symbol"] = link_symbol
    if "symbol" in payload:
        payload["stock_name"] = _stock_name(conn, payload["symbol"])
    set_clause = ", ".join(f"{key} = %s" for key in payload)
    owner_clause = " AND owner_id = %s" if owner_id is not None else ""
    owner_params: tuple[Any, ...] = (owner_id,) if owner_id is not None else ()
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            UPDATE research_note SET {set_clause}, updated_at = now()
            WHERE note_id = %s{owner_clause}
            RETURNING *
            """,  # noqa: S608 - 列名来自白名单
            (*payload.values(), note_id, *owner_params),
        )
        row = cur.fetchone()
    return _note_row(dict(require_row(row))) if row is not None else None


def delete_note(conn: Connection, note_id: int, owner_id: int | None = None) -> bool:
    owner_clause = " AND owner_id = %s" if owner_id is not None else ""
    params: tuple[Any, ...] = (note_id, owner_id) if owner_id is not None else (note_id,)
    with conn.cursor() as cur:
        cur.execute(
            f"DELETE FROM research_note WHERE note_id = %s{owner_clause}",
            params,
        )
        return bool(cur.rowcount)


__all__ = [
    "ARCHIVE_TYPES",
    "archive_current_decision",
    "archive_decision",
    "archive_payload",
    "create_note",
    "delete_note",
    "get_archive",
    "get_note",
    "list_archives",
    "list_notes",
    "update_note",
]
