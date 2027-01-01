"""自选股聚合卡片（票 66）：行情、信号、决策、新闻、LLM 只读拼装。

参考日（as_of）默认最近开市日；所有时间过滤都以参考日为上限，保证复盘时看不到未来数据。
任一来源缺失只把对应字段置空，不阻断整页。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any, cast

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger
from quant.data.calendar import latest_trade_date
from quant.data.news.base import SHANGHAI
from quant.data.store import read_daily
from quant.watchlist.store import default_group_id, list_items

NEWS_WINDOW_DAYS = 7
MAX_ITEMS = 200


def latest_open_date(conn: Connection, today: date | None = None) -> date:
    return latest_trade_date(conn, today)


def build_watchlist(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date | None = None,
    *,
    max_items: int = MAX_ITEMS,
    news_days: int = NEWS_WINDOW_DAYS,
    group_id: int | None = None,
    owner_id: int | None = None,
) -> dict[str, Any]:
    resolved_group = default_group_id(conn, owner_id) if group_id is None else int(group_id)
    items = list_items(conn, resolved_group, owner_id)[: max(0, int(max_items))]
    as_of = trade_date if trade_date is not None else latest_open_date(conn)
    if not items:
        return {
            "as_of": as_of.isoformat(),
            "items": [],
            "missing": [],
            **({"group_id": resolved_group} if group_id is not None else {}),
        }

    symbols = [item["symbol"] for item in items]
    quotes = _quotes(Path(data_dir), symbols, as_of)
    signals = _signals(conn, symbols, as_of)
    decisions = _decisions(conn, as_of)
    news = _news(conn, symbols, as_of, news_days)
    llm = _llm(conn, symbols, as_of)

    enriched: list[dict[str, Any]] = []
    for item in items:
        symbol = item["symbol"]
        quote = quotes.get(symbol) or {}
        source = news.get(symbol) or {}
        enriched.append(
            {
                **item,
                "close": quote.get("close"),
                "prev_close": quote.get("prev_close"),
                "pct_change": quote.get("pct_change"),
                "signal": signals.get(symbol),
                "decision": decisions.get(symbol),
                "news": {
                    "count_7d": int(source.get("count_7d") or 0),
                    "latest_title": source.get("latest_title"),
                    "latest_at": source.get("latest_at"),
                },
                "llm": llm.get(symbol),
            }
        )

    missing: list[str] = []
    if not any(item.get("close") is not None for item in quotes.values()):
        missing.append("daily")
    if not signals:
        missing.append("signal")
    if not decisions:
        missing.append("decision")
    if not any(item.get("count_7d") for item in news.values()):
        missing.append("news")
    if not llm:
        missing.append("llm")
    return {
        "as_of": as_of.isoformat(),
        "items": enriched,
        "missing": missing,
        **({"group_id": resolved_group} if group_id is not None else {}),
    }


def _quotes(data_dir: Path, symbols: list[str], as_of: date) -> dict[str, dict[str, float | None]]:
    cache: dict[str, pd.DataFrame | None] = {}
    quotes: dict[str, dict[str, float | None]] = {}
    for symbol in symbols:
        bars = _bars(data_dir, symbol, as_of, cache)
        if bars is None or bars.empty:
            continue
        closes = pd.to_numeric(bars["close"], errors="coerce")
        valid = bars.assign(_close=closes).dropna(subset=["_close"])
        valid = cast(pd.DataFrame, valid[valid["_close"] > 0])
        if valid.empty:
            continue
        close = float(valid["_close"].iloc[-1])
        prev = float(valid["_close"].iloc[-2]) if len(valid) > 1 else None
        quotes[symbol] = {
            "close": close,
            "prev_close": prev,
            "pct_change": (close / prev - 1.0) if prev else None,
        }
    return quotes


def _bars(
    data_dir: Path,
    symbol: str,
    as_of: date,
    cache: dict[str, pd.DataFrame | None],
) -> pd.DataFrame | None:
    if symbol in cache:
        bars = cache[symbol]
    else:
        try:
            bars = read_daily(data_dir, symbol)
        except Exception as exc:  # noqa: BLE001 - 单只读不到不拖垮整页
            logger.warning("自选股日线 {} 读取失败：{}", symbol, exc)
            bars = None
        cache[symbol] = bars
    if bars is None or bars.empty or not {"date", "close"} <= set(bars.columns):
        return None
    days = pd.to_datetime(bars["date"], errors="coerce").dt.date
    filtered = bars.assign(_day=days)
    return cast(pd.DataFrame, filtered[filtered["_day"].notna() & (filtered["_day"] <= as_of)])


def _signals(conn: Connection, symbols: list[str], as_of: date) -> dict[str, dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH latest AS (
              SELECT DISTINCT ON (symbol)
                     symbol, strategy_id, trade_date, score, weight
              FROM strategy_signal
              WHERE symbol = ANY(%s) AND trade_date <= %s
              ORDER BY symbol, trade_date DESC, score DESC NULLS LAST, id DESC
            )
            SELECT l.symbol, l.trade_date, l.strategy_id, c.name,
                   l.score, l.weight,
                   (
                     SELECT count(*) + 1 FROM strategy_signal s2
                     WHERE s2.strategy_id = l.strategy_id
                       AND s2.trade_date = l.trade_date
                       AND (
                         s2.score > l.score
                         OR (s2.score = l.score AND s2.symbol < l.symbol)
                       )
                   ) AS rank
            FROM latest l
            JOIN strategy_config c ON c.strategy_id = l.strategy_id
            """,
            (symbols, as_of),
        )
        rows = cur.fetchall()
    return {
        str(row[0]): {
            "trade_date": row[1].isoformat() if row[1] is not None else None,
            "strategy_id": int(row[2]),
            "strategy_name": str(row[3] or ""),
            "score": _float(row[4]),
            "weight": _float(row[5]),
            "rank": int(row[6] or 1),
        }
        for row in rows
    }


def _decisions(conn: Connection, as_of: date) -> dict[str, dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, payload FROM decision_report
            WHERE trade_date <= %s
            ORDER BY trade_date DESC LIMIT 1
            """,
            (as_of,),
        )
        row = cur.fetchone()
    if row is None:
        return {}
    report_date, payload = row[0], row[1] or {}
    decisions: dict[str, dict[str, Any]] = {}
    for card in payload.get("cards") or []:
        symbol = str(card.get("symbol") or "")
        if not symbol:
            continue
        decisions[symbol] = {
            "trade_date": report_date.isoformat() if report_date is not None else None,
            "conclusion": card.get("conclusion"),
            "trend": card.get("trend"),
            "close": _float(card.get("close")),
            "levels": card.get("levels") or {},
            "strategy_name": card.get("strategy_name"),
            "rank": card.get("rank"),
        }
    return decisions


def _news(
    conn: Connection, symbols: list[str], as_of: date, days: int
) -> dict[str, dict[str, Any]]:
    end = datetime.combine(as_of, dt_time.max, tzinfo=SHANGHAI)
    since = as_of - timedelta(days=max(1, int(days)))
    start = datetime.combine(since, dt_time.min, tzinfo=SHANGHAI)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, count(*), max(published_at)
            FROM news_item
            WHERE symbol = ANY(%s) AND published_at >= %s AND published_at <= %s
            GROUP BY symbol
            """,
            (symbols, start, end),
        )
        counts = {str(row[0]): (int(row[1]), row[2]) for row in cur.fetchall()}
        cur.execute(
            """
            SELECT DISTINCT ON (symbol) symbol, title, published_at
            FROM news_item
            WHERE symbol = ANY(%s) AND published_at >= %s AND published_at <= %s
            ORDER BY symbol, published_at DESC, news_id DESC
            """,
            (symbols, start, end),
        )
        latest = {
            str(row[0]): {
                "latest_title": row[1],
                "latest_at": row[2].isoformat() if row[2] is not None else None,
            }
            for row in cur.fetchall()
        }
    merged: dict[str, dict[str, Any]] = {}
    for symbol, (count, last_at) in counts.items():
        merged[symbol] = {
            "count_7d": count,
            "latest_title": (latest.get(symbol) or {}).get("latest_title"),
            "latest_at": (latest.get(symbol) or {}).get("latest_at")
            or (last_at.isoformat() if last_at is not None else None),
        }
    return merged


def _llm(conn: Connection, symbols: list[str], as_of: date) -> dict[str, dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (symbol) symbol, trade_date, status, conclusion
            FROM llm_analysis
            WHERE symbol = ANY(%s) AND trade_date <= %s
            ORDER BY symbol, trade_date DESC, analysis_id DESC
            """,
            (symbols, as_of),
        )
        rows = cur.fetchall()
    result: dict[str, dict[str, Any]] = {}
    for symbol, trade_date, status, conclusion in rows:
        body = conclusion if isinstance(conclusion, dict) else {}
        result[str(symbol)] = {
            "trade_date": trade_date.isoformat() if trade_date is not None else None,
            "status": str(status),
            "conclusion": body.get("conclusion") if str(status) == "ok" else None,
        }
    return result


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = ["MAX_ITEMS", "NEWS_WINDOW_DAYS", "build_watchlist", "latest_open_date"]
