"""社区舆情只读端点（票 71）。

采集一律走脚本与调度，本模块只提供读取。所有帖子查询在 SQL 层按
`published_at <= until` 做 PIT 过滤；社区数据缺失时返回空集合而非 500，
因为采集是旁路，不能拖挂前端。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.connection import Connection

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.data.social.store import (
    load_author_board,
    load_posts,
    load_run_summary,
    load_social_heat,
)

router = APIRouter(prefix="/api/social", tags=["social"])


def social_conn() -> Iterator[Connection]:
    """可覆盖的依赖：测试注入独立 schema 的连接，生产用默认 `get_conn`。"""
    with get_conn() as conn:
        yield conn


def social_gate() -> bool:
    """社区采集开关；关闭时不读库、直接返回空集合。"""
    return bool(get_settings().social_crawl_enabled)


def _empty() -> dict[str, Any]:
    return {"items": [], "status": "not_collected", "hint": "社区采集未启用"}


@router.get("/authors")
def list_authors(
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    platform: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    min_score: Annotated[float | None, Query()] = None,
) -> dict[str, Any]:
    if not enabled:
        return _empty()
    items = load_author_board(conn, platform=platform, limit=limit, min_score=min_score)
    return {"items": items, "count": len(items)}


@router.get("/authors/{platform}/{author_id}")
def author_detail(
    platform: str,
    author_id: str,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    if not enabled:
        return {"author": None, "posts": [], "status": "not_collected"}
    board = [
        row
        for row in load_author_board(conn, platform=platform, limit=200)
        if row["author_id"] == author_id
    ]
    if not board:
        raise HTTPException(status_code=404, detail="作者不存在")
    posts = load_posts(conn, platform=platform, author_id=author_id, limit=limit)
    return {"author": board[0], "posts": posts}


@router.get("/stock/{symbol}/posts")
def stock_posts(
    symbol: str,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    if not enabled:
        return _empty()
    items = load_posts(conn, symbol=symbol, since=since, until=until, limit=limit)
    return {"items": items, "count": len(items)}


@router.get("/stock/{symbol}/heat")
def stock_heat(
    symbol: str,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
) -> dict[str, Any]:
    if not enabled:
        return _empty()
    items = load_social_heat(conn, symbol, since=since, until=until)
    return {"items": items, "count": len(items)}


@router.get("/runs")
def run_health(
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    day: Annotated[date | None, Query(alias="date")] = None,
) -> dict[str, Any]:
    if not enabled:
        return {"status": "not_collected", "hint": "社区采集未启用"}
    return load_run_summary(conn, day or date.today())


__all__ = ["router", "social_conn", "social_gate"]
