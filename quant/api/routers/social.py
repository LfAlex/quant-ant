"""社区舆情只读端点（票 71）。

采集一律走脚本与调度，本模块只提供读取。所有帖子查询在 SQL 层按
`published_at <= until` 做 PIT 过滤；社区数据缺失时返回空集合而非 500，
因为采集是旁路，不能拖挂前端。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, time
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from psycopg.connection import Connection
from pydantic import BaseModel, Field

from quant.api.auth import owner_scope
from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.data.calendar import get_prev_trading_day, latest_trade_date
from quant.data.social.base import SHANGHAI, SOCIAL_PLATFORMS, STOCK_RANK_BOARDS
from quant.data.social.hot import TAG_LIVE, TAG_REVIEW, decorate_posts
from quant.data.social.performance import author_stock_performance
from quant.data.social.signals import load_stock_signals, load_symbol_signal_history
from quant.data.social.store import (
    load_author_board,
    load_post_comments,
    load_posts,
    load_rank_concept_heat,
    load_run_summary,
    load_social_heat,
    load_stock_ranks,
    load_stock_topics,
    load_symbol_coverage,
    load_watches,
    remove_watch,
    upsert_watch,
)

router = APIRouter(prefix="/api/social", tags=["social"])


class SocialWatchRequest(BaseModel):
    platform: str
    author_id: str = Field(min_length=1, max_length=64)
    author_name: str = ""
    profile_url: str = ""


def social_conn() -> Iterator[Connection]:
    """可覆盖的依赖：测试注入独立 schema 的连接，生产用默认 `get_conn`。"""
    with get_conn() as conn:
        yield conn


def social_gate() -> bool:
    """社区采集开关；关闭时不读库、直接返回空集合。"""
    return bool(get_settings().social_crawl_enabled)


def _empty() -> dict[str, Any]:
    return {"items": [], "status": "not_collected", "hint": "社区采集未启用"}


def _owner(request: Request) -> int | None:
    user = getattr(request.state, "user", None)
    return owner_scope(user) if user else None


@router.get("/authors")
def list_authors(
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    platform: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    min_score: Annotated[float | None, Query()] = None,
    sort: Annotated[str, Query(pattern="^(fans|score|breadth)$")] = "fans",
    order: Annotated[str, Query(pattern="^(asc|desc)$")] = "desc",
) -> dict[str, Any]:
    if not enabled:
        return _empty()
    items = load_author_board(
        conn,
        platform=platform,
        limit=limit,
        min_score=min_score,
        sort=sort,
        order=order,
    )
    return {"items": items, "count": len(items)}


@router.get("/watch")
def list_watched_authors(
    request: Request,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
) -> dict[str, Any]:
    if not enabled:
        return _empty()
    items = load_watches(conn, owner_id=_owner(request))
    return {"items": items, "count": len(items)}


@router.post("/watch", status_code=201)
def add_watched_author(
    payload: SocialWatchRequest,
    request: Request,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
) -> dict[str, Any]:
    if not enabled:
        raise HTTPException(status_code=403, detail="社区采集未启用")
    try:
        item = upsert_watch(
            conn,
            platform=payload.platform.strip().lower(),
            author_id=payload.author_id,
            author_name=payload.author_name,
            profile_url=payload.profile_url,
            owner_id=_owner(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"item": item}


@router.delete("/watch/{platform}/{author_id}")
def remove_watched_author(
    platform: str,
    author_id: str,
    request: Request,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
) -> dict[str, Any]:
    if not enabled:
        raise HTTPException(status_code=403, detail="社区采集未启用")
    if platform not in SOCIAL_PLATFORMS:
        raise HTTPException(status_code=400, detail="未知平台")
    if not remove_watch(
        conn,
        platform=platform,
        author_id=author_id,
        owner_id=_owner(request),
    ):
        raise HTTPException(status_code=404, detail="该博主不在监听名单")
    return {"removed": True, "platform": platform, "author_id": author_id}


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


@router.get("/authors/{platform}/{author_id}/stocks")
def author_stocks(
    platform: str,
    author_id: str,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    horizons: Annotated[str, Query(pattern="^[0-9,]+$")] = "5,20",
) -> dict[str, Any]:
    """作者关注/持仓个股及后续收益；horizons 为逗号分隔的交易日数。"""
    if not enabled:
        return {"items": [], "summary": {}, "status": "not_collected"}
    values = tuple(sorted({max(1, int(part)) for part in horizons.split(",") if part}))
    if not values or len(values) > 4:
        raise HTTPException(status_code=400, detail="horizons 需为 1~4 个交易日数")
    return author_stock_performance(
        conn,
        Path(get_settings().data_dir),
        platform=platform,
        author_id=author_id,
        horizons=values,
        limit=limit,
    )


POST_TAGS = (TAG_REVIEW, TAG_LIVE)


@router.get("/posts/hot")
def hot_posts(
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    platform: Annotated[str | None, Query()] = None,
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
    tag: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    """全站热门帖子：按热度降序，附带复盘/实盘标签与提及个股。

    默认窗口为「上个交易日 00:00（Asia/Shanghai）→ 当前时刻」，覆盖上个交易日与今天；
    `tag` 按展示层派生标签过滤，候选先按热度多取再截断。
    """
    if not enabled:
        return _empty()
    if platform is not None and platform not in SOCIAL_PLATFORMS:
        raise HTTPException(status_code=400, detail=f"未知社区平台：{platform}")
    if tag is not None and tag not in POST_TAGS:
        options = " / ".join(POST_TAGS)
        raise HTTPException(status_code=400, detail=f"未知帖子标签：{tag}（可选 {options}）")
    now = datetime.now(SHANGHAI)
    if since is None:
        try:
            start_day = get_prev_trading_day(conn, now.date()) or latest_trade_date(
                conn, now.date()
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        since = datetime.combine(start_day, time.min, tzinfo=SHANGHAI)
    if until is None:
        until = now
    candidate_limit = min(limit * 20, 2000) if tag is not None else limit
    items = load_posts(
        conn,
        platform=platform,
        since=since,
        until=until,
        limit=candidate_limit,
        sort="hot",
    )
    decorated = decorate_posts(conn, items)
    if tag is not None:
        decorated = [item for item in decorated if tag in item["tags"]][:limit]
    return {
        "items": decorated,
        "count": len(decorated),
        "since": since.isoformat(),
        "until": until.isoformat(),
        "tag": tag,
    }


@router.get("/stock/{symbol}/posts")
def stock_posts(
    symbol: str,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
    platform: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    sort: Annotated[str, Query(pattern="^(recent|hot)$")] = "recent",
) -> dict[str, Any]:
    if not enabled:
        return _empty()
    if platform is not None and platform not in SOCIAL_PLATFORMS:
        raise HTTPException(status_code=400, detail=f"未知社区平台：{platform}")
    items = load_posts(
        conn,
        symbol=symbol,
        platform=platform,
        since=since,
        until=until,
        limit=limit,
        sort=sort,
    )
    return {"items": items, "count": len(items)}


@router.get("/stock/{symbol}/posts/{post_id}/comments")
def stock_post_comments(
    symbol: str,
    post_id: str,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    platform: Annotated[str, Query(pattern="^[a-z]+$")] = "ths",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """热门帖子评论；评论缺失时返回空集合，不 404（采集是旁路）。"""
    if not enabled:
        return _empty()
    if platform not in SOCIAL_PLATFORMS:
        raise HTTPException(status_code=400, detail=f"未知社区平台：{platform}")
    items = load_post_comments(conn, platform=platform, post_id=post_id, limit=limit)
    return {"items": items, "count": len(items), "symbol": symbol}


@router.get("/stock/{symbol}/topics")
def stock_topics(
    symbol: str,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    platform: Annotated[str | None, Query()] = None,
    day: Annotated[date | None, Query(alias="date")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """个股热门话题（相关社区 / 社区投票 / 情绪指标）；给日期时做 PIT。"""
    if not enabled:
        return _empty()
    if platform is not None and platform not in SOCIAL_PLATFORMS:
        raise HTTPException(status_code=400, detail=f"未知社区平台：{platform}")
    items = load_stock_topics(conn, symbol, platform=platform, day=day, limit=limit)
    return {"items": items, "count": len(items)}


@router.get("/stock/{symbol}/coverage")
def stock_coverage(
    symbol: str,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
) -> dict[str, Any]:
    """个股社区数据覆盖度；用于解释搜不到讨论是没采集还是确实没讨论。"""
    if not enabled:
        return {
            **_empty(),
            "symbol": symbol,
            "post_count": 0,
            "latest_post_at": None,
            "in_universe": False,
            "last_selected": None,
            "sources": [],
        }
    return load_symbol_coverage(conn, symbol)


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


@router.get("/signals")
def stock_signals(
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    day: Annotated[date | None, Query(alias="date")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    surge: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """个股日度舆情热度榜；`surge=true` 只看异动。"""
    if not enabled:
        return _empty()
    return load_stock_signals(conn, day=day, limit=limit, only_surge=surge)


@router.get("/stock/{symbol}/signal")
def stock_signal_history(
    symbol: str,
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    days: Annotated[int, Query(ge=1, le=120)] = 30,
) -> dict[str, Any]:
    """个股舆情热度信号序列（升序）与最新一日。"""
    if not enabled:
        return {"symbol": symbol, "items": [], "latest": None, "status": "not_collected"}
    return load_symbol_signal_history(conn, symbol, days=days)


@router.get("/hot-stocks")
def hot_stocks(
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    platform: Annotated[str | None, Query()] = None,
    board: Annotated[str | None, Query()] = None,
    day: Annotated[date | None, Query(alias="date")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    """平台人气个股榜；未指定日期时返回每个榜单最新一期。"""
    if not enabled:
        return _empty()
    if platform is not None and platform not in STOCK_RANK_BOARDS:
        raise HTTPException(status_code=400, detail=f"未知平台：{platform}")
    all_boards = {b for boards in STOCK_RANK_BOARDS.values() for b in boards}
    if board is not None and board not in all_boards:
        raise HTTPException(status_code=400, detail=f"未知榜单口径：{board}")
    items = load_stock_ranks(conn, platform=platform, board=board, rank_date=day, limit=limit)
    return {"items": items, "count": len(items)}


@router.get("/hot-concepts")
def hot_concepts(
    conn: Annotated[Connection, Depends(social_conn)],
    enabled: Annotated[bool, Depends(social_gate)],
    platform: Annotated[str | None, Query()] = None,
    board: Annotated[str | None, Query()] = None,
    day: Annotated[date | None, Query(alias="date")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> dict[str, Any]:
    """最新一期榜单的题材热度统计（上榜只数与平均排名）。"""
    if not enabled:
        return _empty()
    items = load_rank_concept_heat(conn, platform=platform, board=board, rank_date=day, limit=limit)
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
