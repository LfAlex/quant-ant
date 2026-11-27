"""复盘模板与市场分析聚合（票 38）。

所有数据均来自本地表/本地 Parquet，不引入新数据源：
- 涨停复盘：limit_pool + trade_calendar
- 龙虎榜复盘：top_traders
- 爆量复盘：data/daily 日线
- 情绪复盘：limit_pool + 日线 + margin_trading_detail
- 市场分析：指数快照 Parquet + sw_industry_map + 日线
"""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from psycopg.connection import Connection

from quant.core.jsonutil import jsonable
from quant.data.etf_share import CORE_ETFS, load_etf_shares
from quant.data.fund_flow import load_fund_flow

STAGE_LABELS = ("冰点", "修复", "发酵", "高潮", "退潮")
SEAT_INSTITUTION = "机构"
SEAT_NORTHBOUND = "北向"
SEAT_HOT_MONEY = "游资"
INDEX_CSI300 = "000300.SH"


def trading_days(conn: Connection, end: date, limit: int) -> list[date]:
    """end 及之前最近 limit 个交易日（升序）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT cal_date FROM trade_calendar
            WHERE cal_date <= %s AND is_open
            ORDER BY cal_date DESC LIMIT %s
            """,
            (end, limit),
        )
        rows = [row[0] for row in cur.fetchall()]
    return sorted(rows)


def _pool_counts(conn: Connection, days: list[date]) -> dict[date, dict[str, int]]:
    if not days:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, pool_type, count(*)::int, max(consec_boards)
            FROM limit_pool
            WHERE trade_date = ANY(%s)
            GROUP BY trade_date, pool_type
            """,
            (days,),
        )
        rows = cur.fetchall()
    result: dict[date, dict[str, int]] = {}
    for trade_date, pool_type, count, max_boards in rows:
        slot = result.setdefault(trade_date, {"limit_up": 0, "limit_break": 0, "max_boards": 0})
        if pool_type == "zt":
            slot["limit_up"] = int(count)
            slot["max_boards"] = int(max_boards or 0)
        elif pool_type == "zb":
            slot["limit_break"] = int(count)
    return result


def limit_up_review(conn: Connection, trade_date: date, *, window: int = 20) -> dict[str, Any]:
    """涨停复盘：家数曲线、连板梯队、炸板榜、封板质量。"""
    days = trading_days(conn, trade_date, window)
    counts = _pool_counts(conn, days)
    collected: set[date] = set()
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('task_work_item')")
        has_work_items = cur.fetchone()[0] is not None
        if has_work_items:
            cur.execute(
                """
                SELECT DISTINCT (result->>'trade_date')::date
                FROM task_work_item
                WHERE channel = 'limit_pool' AND status IN ('succeeded', 'skipped')
                  AND result->>'trade_date' IS NOT NULL
                  AND (result->>'trade_date')::date = ANY(%s)
                """,
                (days,),
            )
            collected = {row[0] for row in cur.fetchall()}
    curve = []
    for day in days:
        present = day in counts or day in collected
        curve.append(
            {
                "trade_date": day.isoformat(),
                "limit_up": counts.get(day, {}).get("limit_up", 0) if present else None,
                "limit_break": counts.get(day, {}).get("limit_break", 0) if present else None,
                "max_boards": counts.get(day, {}).get("max_boards", 0) if present else None,
                "missing": not present,
            }
        )

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, pool_type, consec_boards, first_time, last_time,
                   open_count, seal_amount, seal_rate, turnover_rate, amount
            FROM limit_pool WHERE trade_date = %s
            ORDER BY pool_type, consec_boards DESC NULLS LAST, seal_amount DESC NULLS LAST
            """,
            (trade_date,),
        )
        rows = cur.fetchall()

    symbols = [row[0] for row in rows]
    with conn.cursor() as cur:
        cur.execute("SELECT symbol, name FROM stock WHERE symbol = ANY(%s)", (symbols,))
        names = {row[0]: row[1] for row in cur.fetchall()}
        concepts: dict[str, list[str]] = defaultdict(list)
        cur.execute("SELECT to_regclass('concept_member')")
        concept_table = cur.fetchone()
        if concept_table and concept_table[0] is not None:
            cur.execute(
                """
                SELECT symbol, concept_name FROM concept_member
                WHERE snap_date = (SELECT max(snap_date) FROM concept_member)
                  AND symbol = ANY(%s)
                ORDER BY symbol, concept_name
                """,
                (symbols,),
            )
            for symbol, concept_name in cur.fetchall():
                concepts[symbol].append(concept_name)
        fund_flows = {}
        cur.execute("SELECT to_regclass('fund_flow')")
        fund_flow_table = cur.fetchone()
        if fund_flow_table and fund_flow_table[0] is not None:
            cur.execute(
                "SELECT symbol, main_net_amount FROM fund_flow "
                "WHERE trade_date = %s AND symbol = ANY(%s)",
                (trade_date, symbols),
            )
            fund_flows = {row[0]: _float(row[1]) for row in cur.fetchall()}

    def pool_item(row: tuple) -> dict[str, Any]:
        return _pool_row(
            row,
            name=names.get(row[0], ""),
            concepts=concepts.get(row[0], []),
            main_net_amount=fund_flows.get(row[0]),
        )

    zt = [pool_item(row) for row in rows if row[1] == "zt"]
    zb = [pool_item(row) for row in rows if row[1] == "zb"]
    zt.sort(key=_limit_up_order)

    ladder_map: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in zt:
        ladder_map[int(item["consec_boards"] or 1)].append(item)
    ladder = [
        {
            "boards": boards,
            "count": len(items),
            "symbols": items,
            "themes": _theme_groups(items),
        }
        for boards, items in sorted(ladder_map.items(), reverse=True)
    ]

    leaders = sorted(
        zt,
        key=lambda item: (-(item["consec_boards"] or 0), *_limit_up_order(item)),
    )

    break_list = sorted(
        zb,
        key=lambda item: (-(item["open_count"] or 0), -(item["amount"] or 0)),
    )

    seal_rates = [item["seal_rate"] for item in zt if item["seal_rate"] is not None]
    seal_quality = {
        "count": len(zt),
        "avg_seal_rate": _round(np.mean(seal_rates)) if seal_rates else None,
        "median_seal_rate": _round(np.median(seal_rates)) if seal_rates else None,
        "one_word_count": sum(1 for item in zt if item["open_count"] == 0),
        "open_distribution": {
            "0": sum(1 for item in zt if item["open_count"] == 0),
            "1": sum(1 for item in zt if item["open_count"] == 1),
            "2+": sum(1 for item in zt if item["open_count"] >= 2),
        },
        "top_seal": leaders[:5],
    }

    summary = {
        "limit_up": len(zt),
        "limit_break": len(zb),
        "break_rate": _round(len(zb) / len(rows)) if rows else None,
        "max_boards": max((int(item["consec_boards"] or 1) for item in zt), default=0),
        "window_days": len(days),
        "missing_days": sum(1 for item in curve if item["missing"]),
    }
    return jsonable(
        {
            "trade_date": trade_date.isoformat(),
            "empty": not rows,
            "summary": summary,
            "curve": curve,
            "ladder": ladder,
            "leaders": leaders,
            "break_list": break_list,
            "seal_quality": seal_quality,
        }
    )


def _pool_row(
    row: tuple,
    *,
    name: str = "",
    concepts: list[str] | None = None,
    main_net_amount: float | None = None,
) -> dict[str, Any]:
    return {
        "symbol": row[0],
        "name": name,
        "pool_type": row[1],
        "consec_boards": int(row[2] or 1) if row[2] is not None else None,
        "first_time": row[3].isoformat() if hasattr(row[3], "isoformat") else row[3],
        "last_time": row[4].isoformat() if hasattr(row[4], "isoformat") else row[4],
        "open_count": int(row[5] or 0),
        "seal_amount": _float(row[6]),
        "seal_rate": _float(row[7]),
        "turnover_rate": _float(row[8]),
        "amount": _float(row[9]),
        "concepts": concepts or [],
        "main_net_amount": main_net_amount,
    }


def _limit_up_order(item: dict[str, Any]) -> tuple[str, float, float]:
    return (
        str(item.get("first_time") or "9999-12-31 23:59:59"),
        -(item.get("main_net_amount") or 0.0),
        -(item.get("seal_amount") or 0.0),
    )


def _theme_groups(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        for concept in item["concepts"] or ["未分类"]:
            groups[concept].append(item)
    ordered = sorted(
        groups.items(),
        key=lambda entry: (_limit_up_order(entry[1][0]), -len(entry[1]), entry[0]),
    )
    return [{"name": name, "count": len(group), "symbols": group} for name, group in ordered]


def top_traders_review(
    conn: Connection, trade_date: date, *, top: int | None = None
) -> dict[str, Any]:
    """龙虎榜复盘：席位榜、机构/北向/游资分类、个股净买榜。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, reason, seat_name, buy_amount, sell_amount, net_amount
            FROM top_traders WHERE trade_date = %s
            ORDER BY (seat_name = '') ASC, abs(net_amount) DESC NULLS LAST
            """,
            (trade_date,),
        )
        rows = cur.fetchall()
        symbols_in_rows = sorted({row[0] for row in rows})
        cur.execute("SELECT symbol, name FROM stock WHERE symbol = ANY(%s)", (symbols_in_rows,))
        names = {row[0]: row[1] for row in cur.fetchall()}

    seats: dict[str, dict[str, Any]] = {}
    symbols: dict[str, dict[str, Any]] = {}
    categories: dict[str, dict[str, Any]] = {
        label: {"label": label, "rows": 0, "buy": 0.0, "sell": 0.0, "net": 0.0}
        for label in (SEAT_INSTITUTION, SEAT_NORTHBOUND, SEAT_HOT_MONEY)
    }
    raw: list[dict[str, Any]] = []
    for symbol, reason, seat_name, buy, sell, net in rows:
        seat_name = str(seat_name or "-")
        category = _seat_category(seat_name)
        buy_f, sell_f, net_f = _float(buy) or 0.0, _float(sell) or 0.0, _float(net) or 0.0
        raw.append(
            {
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "reason": reason,
                "seat_name": seat_name,
                "category": category,
                "buy_amount": buy_f,
                "sell_amount": sell_f,
                "net_amount": net_f,
            }
        )
        seat = seats.setdefault(
            seat_name,
            {
                "seat_name": seat_name,
                "category": category,
                "buy_amount": 0.0,
                "sell_amount": 0.0,
                "net_amount": 0.0,
                "stock_details": {},
            },
        )
        seat["buy_amount"] += buy_f
        seat["sell_amount"] += sell_f
        seat["net_amount"] += net_f
        detail = seat["stock_details"].setdefault(
            symbol,
            {
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "buy_amount": 0.0,
                "sell_amount": 0.0,
                "net_amount": 0.0,
            },
        )
        detail["buy_amount"] += buy_f
        detail["sell_amount"] += sell_f
        detail["net_amount"] += net_f

        stock = symbols.setdefault(
            symbol,
            {
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "buy_amount": 0.0,
                "sell_amount": 0.0,
                "net_amount": 0.0,
                "reasons": [],
            },
        )
        stock["buy_amount"] += buy_f
        stock["sell_amount"] += sell_f
        stock["net_amount"] += net_f
        if reason and reason not in stock["reasons"]:
            stock["reasons"].append(reason)

        bucket = categories[category]
        bucket["rows"] += 1
        bucket["buy"] += buy_f
        bucket["sell"] += sell_f
        bucket["net"] += net_f

    seat_ranking = []
    for seat in seats.values():
        details = sorted(
            seat.pop("stock_details").values(),
            key=lambda item: item["net_amount"],
            reverse=True,
        )
        seat_ranking.append(
            {
                **seat,
                "symbols": len(details),
                "bought_stocks": [item for item in details if item["buy_amount"] > 0],
                "sold_stocks": [item for item in details if item["sell_amount"] > 0],
            }
        )
    seat_ranking.sort(key=lambda item: item["net_amount"], reverse=True)
    symbol_ranking = sorted(symbols.values(), key=lambda item: item["net_amount"], reverse=True)
    if top is not None:
        seat_ranking = seat_ranking[:top]
        symbol_ranking = symbol_ranking[:top]

    summary = {
        "rows": len(rows),
        "seats": len(seats),
        "symbols": len(symbols),
        "institution_net": _round(categories[SEAT_INSTITUTION]["net"]),
        "northbound_net": _round(categories[SEAT_NORTHBOUND]["net"]),
        "hot_money_net": _round(categories[SEAT_HOT_MONEY]["net"]),
    }
    return jsonable(
        {
            "trade_date": trade_date.isoformat(),
            "empty": not rows,
            "summary": summary,
            "seats": seat_ranking,
            "symbols": symbol_ranking,
            "categories": list(categories.values()),
            "rows": raw,
        }
    )


def _seat_category(seat_name: str) -> str:
    if "机构专用" in seat_name:
        return SEAT_INSTITUTION
    if "沪股通" in seat_name or "深股通" in seat_name:
        return SEAT_NORTHBOUND
    return SEAT_HOT_MONEY


_FRAME_CACHE: dict[tuple[str, date, date], tuple[float, pd.DataFrame]] = {}
_FRAME_TTL = 300.0


def load_recent_daily(data_dir: Path | str, start: date, end: date) -> pd.DataFrame:
    """读取本地日线（不复权原始列），限定日期区间。

    日线按日更新，5 分钟内复用扫描结果，避免复盘页多次全量读盘。
    """
    root = Path(data_dir)
    key = (str(root.resolve()), start, end)
    cached = _FRAME_CACHE.get(key)
    if cached is not None and time.monotonic() - cached[0] < _FRAME_TTL:
        return cached[1].copy()
    frame = _scan_daily(root, start, end)
    _FRAME_CACHE[key] = (time.monotonic(), frame)
    return frame.copy()


def _scan_daily(root: Path, start: date, end: date) -> pd.DataFrame:
    root = root / "daily"
    frames: list[pd.DataFrame] = []
    for year in range(start.year, end.year + 1):
        year_dir = root / f"year={year}"
        if not year_dir.exists():
            continue
        for path in year_dir.glob("symbol=*.parquet"):
            frame = pd.read_parquet(path)
            if frame.empty:
                continue
            dates = pd.to_datetime(frame["date"]).dt.date
            window = frame[(dates >= start) & (dates <= end)].copy()
            if window.empty:
                continue
            window["symbol"] = path.stem.replace("symbol=", "")
            frames.append(window)
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def volume_review(
    conn: Connection,
    trade_date: date,
    data_dir: Path | str,
    *,
    top: int = 30,
    ratio_threshold: float = 2.0,
) -> dict[str, Any]:
    """爆量复盘：量比×涨幅、换手异常。"""
    days = trading_days(conn, trade_date, 6)
    if not days or days[-1] != trade_date:
        days = [*days, trade_date]
    start = days[0]
    frame = load_recent_daily(data_dir, start, trade_date)
    if frame.empty:
        return jsonable(
            {
                "trade_date": trade_date.isoformat(),
                "empty": True,
                "summary": {"symbols": 0, "above_threshold": 0},
                "burst": [],
                "turnover": [],
                "stats": {},
            }
        )

    frame["trade_date"] = pd.to_datetime(frame["date"]).dt.date
    latest = frame[frame["trade_date"] == trade_date].copy()
    history = frame[frame["trade_date"] < trade_date]

    vol_mean = history.groupby("symbol")["volume"].mean()
    amount_mean = history.groupby("symbol")["amount"].mean()
    turnover_mean = history.groupby("symbol")["turnover_rate"].mean()

    latest = latest.set_index("symbol")
    latest["vol_ratio_5"] = latest["volume"] / vol_mean.reindex(latest.index)
    latest["amount_ratio_5"] = latest["amount"] / amount_mean.reindex(latest.index)
    latest["turnover_ratio_5"] = latest["turnover_rate"] / turnover_mean.reindex(latest.index)
    latest["score"] = latest["vol_ratio_5"] * latest["pct_change"]

    valid = latest[np.isfinite(latest["vol_ratio_5"])].copy()
    burst = (
        valid.sort_values("score", ascending=False)
        .head(top)
        .reset_index()
        .rename(columns={"index": "symbol"})
    )
    turnover = (
        valid[np.isfinite(valid["turnover_ratio_5"])]
        .sort_values("turnover_ratio_5", ascending=False)
        .head(top)
        .reset_index()
        .rename(columns={"index": "symbol"})
    )

    def _rows(table: pd.DataFrame) -> list[dict[str, Any]]:
        return [
            {
                "symbol": row["symbol"],
                "pct_change": _round(row.get("pct_change")),
                "vol_ratio_5": _round(row.get("vol_ratio_5"), 3),
                "amount_ratio_5": _round(row.get("amount_ratio_5"), 3),
                "turnover_ratio_5": _round(row.get("turnover_ratio_5"), 3),
                "turnover_rate": _round(row.get("turnover_rate")),
                "amount": _float(row.get("amount")),
                "score": _round(row.get("score"), 3),
            }
            for _, row in table.iterrows()
        ]

    above = int((valid["vol_ratio_5"] >= ratio_threshold).sum())
    summary = {
        "symbols": int(len(valid)),
        "above_threshold": above,
        "ratio_threshold": ratio_threshold,
    }
    stats = {
        "avg_vol_ratio": _round(valid["vol_ratio_5"].mean(), 3) if len(valid) else None,
        "max_vol_ratio": _round(valid["vol_ratio_5"].max(), 3) if len(valid) else None,
        "avg_pct_change": _round(valid["pct_change"].mean()) if len(valid) else None,
        "up_count": int((valid["pct_change"] > 0).sum()),
        "down_count": int((valid["pct_change"] < 0).sum()),
    }
    return jsonable(
        {
            "trade_date": trade_date.isoformat(),
            "empty": valid.empty,
            "summary": summary,
            "burst": _rows(burst),
            "turnover": _rows(turnover),
            "stats": stats,
        }
    )


def sentiment_review(
    conn: Connection,
    trade_date: date,
    data_dir: Path | str,
    *,
    frame: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """情绪复盘：五段位置、两融、涨跌家数、温度计。"""
    days = trading_days(conn, trade_date, 20)
    counts = _pool_counts(conn, days)
    curve = [
        {
            "trade_date": day.isoformat(),
            "limit_up": counts.get(day, {}).get("limit_up", 0),
            "limit_break": counts.get(day, {}).get("limit_break", 0),
            "max_boards": counts.get(day, {}).get("max_boards", 0),
        }
        for day in days
    ]
    today = counts.get(trade_date, {"limit_up": 0, "limit_break": 0, "max_boards": 0})

    if frame is None:
        frame = load_recent_daily(data_dir, trade_date, trade_date)
    breadth = _breadth_from_frame(frame)
    margin = _margin_snapshot(conn, trade_date)

    zt = int(today["limit_up"])
    zb = int(today["limit_break"])
    height = int(today["max_boards"])
    break_ratio = zb / (zt + zb) if zt + zb else None

    zt_score = _clamp(zt / 60 * 100)
    height_score = _clamp(height / 6 * 100)
    break_score = 100.0 if break_ratio is None else _clamp((1 - break_ratio) * 100)
    breadth_score = _breadth_score(breadth)
    margin_score = _margin_score(margin)

    components = {
        "limit_up": {"score": _round(zt_score), "value": zt, "weight": 0.3},
        "height": {"score": _round(height_score), "value": height, "weight": 0.2},
        "seal": {
            "score": _round(break_score),
            "value": _round(break_ratio, 3),
            "weight": 0.2,
        },
        "breadth": {
            "score": _round(breadth_score),
            "value": breadth.get("up_ratio"),
            "weight": 0.2,
        },
        "margin": {"score": _round(margin_score), "value": margin.get("delta_5d"), "weight": 0.1},
    }
    usable = [item for item in components.values() if item["score"] is not None]
    weight_total = sum(item["weight"] for item in usable)
    thermometer = (
        _round(sum(item["score"] * item["weight"] for item in usable) / weight_total)
        if weight_total
        else 0.0
    )

    trend = _trend(curve)
    stage = _stage(thermometer or 0.0, trend)

    return jsonable(
        {
            "trade_date": trade_date.isoformat(),
            "empty": not days,
            "summary": {
                "thermometer": thermometer,
                "stage": stage,
                "trend": trend,
                "limit_up": zt,
                "limit_break": zb,
                "max_boards": height,
            },
            "five_stage": {"stage": stage, "trend": trend, "components": components},
            "thermometer": {
                "value": thermometer,
                "components": components,
                "labels": list(STAGE_LABELS),
            },
            "advance_decline": breadth,
            "margin": margin,
            "limit_stats": today,
            "curve": curve,
        }
    )


def _breadth(conn: Connection, trade_date: date, data_dir: Path | str) -> dict[str, Any]:
    frame = load_recent_daily(data_dir, trade_date, trade_date)
    return _breadth_from_frame(frame)


def _breadth_from_frame(frame: pd.DataFrame) -> dict[str, Any]:
    if frame.empty:
        return {
            "up": 0,
            "down": 0,
            "flat": 0,
            "limit_up": 0,
            "limit_down": 0,
            "up_ratio": None,
            "avg_pct": None,
            "total_amount": None,
        }
    pct = pd.to_numeric(frame["pct_change"], errors="coerce").dropna()
    up = int((pct > 0).sum())
    down = int((pct < 0).sum())
    flat = int((pct == 0).sum())
    return {
        "up": up,
        "down": down,
        "flat": flat,
        "limit_up": int((pct >= 9.5).sum()),
        "limit_down": int((pct <= -9.5).sum()),
        "up_ratio": _round(up / (up + down)) if up + down else None,
        "avg_pct": _round(pct.mean()) if len(pct) else None,
        "total_amount": _float(pd.to_numeric(frame["amount"], errors="coerce").sum()),
    }


def _margin_snapshot(conn: Connection, trade_date: date) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, sum(margin_bal), sum(margin_buy), sum(short_bal)
            FROM margin_trading_detail
            WHERE trade_date <= %s
            GROUP BY trade_date ORDER BY trade_date DESC LIMIT 6
            """,
            (trade_date,),
        )
        rows = cur.fetchall()
    if not rows:
        return {"balance": None, "delta_5d": None, "change_pct": None, "margin_buy": None}
    latest_date, balance, margin_buy, short_bal = rows[0]
    balance_f = _float(balance)
    oldest = _float(rows[-1][1])
    delta = None if balance_f is None or oldest is None else balance_f - oldest
    change = None if delta is None or not oldest else delta / oldest
    return {
        "trade_date": latest_date.isoformat(),
        "balance": balance_f,
        "delta_5d": delta,
        "change_pct": change,
        "margin_buy": _float(margin_buy),
        "short_balance": _float(short_bal),
        "window": len(rows),
    }


def market_overview(conn: Connection, trade_date: date, data_dir: Path | str) -> dict[str, Any]:
    """市场分析聚合：指数、行业热力、涨跌家数、涨停统计。"""
    frame = load_recent_daily(data_dir, trade_date, trade_date)
    breadth = _breadth_from_frame(frame)
    days = trading_days(conn, trade_date, 20)
    counts = _pool_counts(conn, days)
    today = counts.get(trade_date, {"limit_up": 0, "limit_break": 0, "max_boards": 0})

    industries = _industry_heat(conn, frame)
    industry_fund_flow = _industry_fund_flow(conn, days[-3:])
    national_team_proxy = _national_team_proxy(conn, days)
    indexes = _index_snapshot(data_dir, trade_date)

    sentiment = sentiment_review(conn, trade_date, data_dir, frame=frame)

    return jsonable(
        {
            "trade_date": trade_date.isoformat(),
            "empty": not days or (breadth.get("up", 0) + breadth.get("down", 0) == 0),
            "indexes": indexes,
            "breadth": breadth,
            "industries": industries,
            "industry_fund_flow": industry_fund_flow,
            "national_team_proxy": national_team_proxy,
            "limit_stats": today,
            "sentiment": sentiment["summary"],
        }
    )


def _industry_heat(conn: Connection, frame: pd.DataFrame) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            -- 市场热度按一级行业聚合：sw_name 现在是二级（133 类），
            -- 直接分组会把热力表切得过碎，parent_name 才是原来的 31 类口径。
            SELECT DISTINCT ON (symbol) symbol, COALESCE(parent_name, sw_name) AS industry
            FROM sw_industry_map
            ORDER BY symbol, effective_date DESC
            """
        )
        mapping = {str(row[0]): str(row[1]) for row in cur.fetchall()}
    if not mapping or frame.empty:
        return []
    frame["symbol"] = frame["symbol"].astype(str)
    frame = frame[frame["symbol"].isin(mapping)]
    frame["industry"] = frame["symbol"].map(mapping)
    frame["pct_change"] = pd.to_numeric(frame["pct_change"], errors="coerce")
    frame["amount"] = pd.to_numeric(frame["amount"], errors="coerce")
    grouped = frame.groupby("industry")
    rows = []
    for industry, group in grouped:
        pct = group["pct_change"].dropna()
        if pct.empty:
            continue
        rows.append(
            {
                "industry": industry,
                "avg_pct": _round(pct.mean()),
                "up": int((pct > 0).sum()),
                "down": int((pct < 0).sum()),
                "count": int(len(pct)),
                "amount": _float(group["amount"].sum()),
            }
        )
    rows.sort(key=lambda item: item["avg_pct"] or 0.0, reverse=True)
    return rows


def _industry_fund_flow(conn: Connection, days: list[date]) -> dict[str, Any]:
    if not days:
        return _aggregate_industry_fund_flow(pd.DataFrame(), {}, days)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (symbol) symbol, sw_name
            FROM sw_industry_map
            WHERE effective_date <= %s
            ORDER BY symbol, effective_date DESC
            """,
            (days[-1],),
        )
        mapping = {str(row[0]): str(row[1]) for row in cur.fetchall()}
    frame = load_fund_flow(conn, days[0], days[-1])
    return _aggregate_industry_fund_flow(frame, mapping, days)


def _aggregate_industry_fund_flow(
    frame: pd.DataFrame,
    mapping: dict[str, str],
    days: list[date],
    *,
    min_coverage: float = 0.95,
) -> dict[str, Any]:
    """按申万行业聚合同一口径资金流；缺数或跨源时不生成连续结论。"""
    result: dict[str, Any] = {
        "status": "unavailable",
        "classification": "sw_l1",
        "metric": "main_net_amount",
        "source": None,
        "unit": "CNY",
        "window": len(days),
        "trade_dates": [day.isoformat() for day in days],
        "days": [],
        "items": [],
    }
    if not days or not mapping:
        return result

    expected_total = len(mapping)
    if frame is None or frame.empty:
        frame = pd.DataFrame(columns=["trade_date", "symbol", "main_net_amount", "source"])
    else:
        frame = frame.copy()
        frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.date
        frame["symbol"] = frame["symbol"].astype(str)
        frame["main_net_amount"] = pd.to_numeric(frame["main_net_amount"], errors="coerce")
        frame = frame[
            frame["trade_date"].isin(days)
            & frame["symbol"].isin(mapping)
            & frame["main_net_amount"].notna()
        ]

    sources = sorted(str(value) for value in frame["source"].dropna().unique())
    result["source"] = sources[0] if len(sources) == 1 else None
    day_ready: dict[date, bool] = {}
    day_frames: dict[date, pd.DataFrame] = {}
    for day in days:
        day_frame = frame[frame["trade_date"] == day]
        day_frames[day] = day_frame
        day_sources = sorted(str(value) for value in day_frame["source"].dropna().unique())
        covered = int(day_frame["symbol"].nunique())
        coverage = covered / expected_total if expected_total else 0.0
        ready = len(day_sources) == 1 and coverage >= min_coverage
        day_ready[day] = ready
        result["days"].append(
            {
                "trade_date": day.isoformat(),
                "status": (
                    "ready" if ready else ("incomparable" if len(day_sources) > 1 else "partial")
                ),
                "source": day_sources[0] if len(day_sources) == 1 else None,
                "covered_symbols": covered,
                "expected_symbols": expected_total,
                "coverage_ratio": _round(coverage, 4),
            }
        )

    if not frame.empty:
        if len(sources) > 1 or any(
            day_frame["source"].nunique() > 1 for day_frame in day_frames.values()
        ):
            result["status"] = "incomparable"
        elif len(days) == 3 and all(day_ready.values()):
            result["status"] = "ready"
        else:
            result["status"] = "partial"

    items = []
    for industry in sorted(set(mapping.values())):
        symbols = {symbol for symbol, name in mapping.items() if name == industry}
        expected = len(symbols)
        daily = []
        amounts = []
        item_ready = result["status"] == "ready"
        for day in days:
            industry_frame = day_frames[day][day_frames[day]["symbol"].isin(symbols)]
            covered = int(industry_frame["symbol"].nunique())
            coverage = covered / expected if expected else 0.0
            amount = _float(industry_frame["main_net_amount"].sum()) if covered else None
            item_ready = item_ready and coverage >= min_coverage and amount is not None
            amounts.append(amount)
            daily.append(
                {
                    "trade_date": day.isoformat(),
                    "amount": amount,
                    "covered_symbols": covered,
                    "expected_symbols": expected,
                    "coverage_ratio": _round(coverage, 4),
                }
            )
        cumulative = _float(sum(amounts)) if item_ready and len(amounts) == 3 else None
        direction = None
        if cumulative is not None:
            if all(amount > 0 for amount in amounts):
                direction = "inflow"
            elif all(amount < 0 for amount in amounts):
                direction = "outflow"
            else:
                direction = "mixed"
        items.append(
            {
                "industry": industry,
                "status": "ready" if cumulative is not None else "data_insufficient",
                "daily": daily,
                "cumulative_amount": cumulative,
                "streak_direction": direction,
                "streak_days": 3 if direction in {"inflow", "outflow"} else 0,
            }
        )
    items.sort(
        key=lambda item: (
            item["cumulative_amount"] if item["cumulative_amount"] is not None else float("-inf")
        ),
        reverse=True,
    )
    result["items"] = items
    return result


def _national_team_proxy(conn: Connection, days: list[date]) -> dict[str, Any]:
    window = days[-3:]
    previous_day = days[-4] if len(days) >= 4 else None
    if not window or previous_day is None:
        return _aggregate_etf_subscription_proxy(pd.DataFrame(), window, previous_day, CORE_ETFS)
    frame = load_etf_shares(conn, previous_day, window[-1], symbols=list(CORE_ETFS))
    return _aggregate_etf_subscription_proxy(frame, window, previous_day, CORE_ETFS)


def _aggregate_etf_subscription_proxy(
    frame: pd.DataFrame,
    days: list[date],
    previous_day: date | None,
    etfs: dict[str, str],
) -> dict[str, Any]:
    """用核心宽基 ETF 份额差估算净申购，不推断实际申购主体。"""
    result: dict[str, Any] = {
        "status": "unavailable",
        "method": "broad_etf_share_change",
        "display_name": "核心宽基ETF净申购估算（国家队观察代理）",
        "unit": "CNY",
        "trade_dates": [day.isoformat() for day in days],
        "days": [],
        "items": [],
        "cumulative_estimated_amount": None,
        "disclaimer": (
            "该指标反映所选宽基ETF整体份额变化，不能识别申购主体，"
            "不代表中央汇金、证金等国家队的实际每日净买入。"
        ),
    }
    if not days or previous_day is None or not etfs:
        return result
    if frame is None or frame.empty:
        frame = pd.DataFrame(
            columns=["trade_date", "symbol", "name", "shares", "reference_price", "source"]
        )
    else:
        frame = frame.copy()
        frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.date
        frame["symbol"] = frame["symbol"].astype(str)
        frame["shares"] = pd.to_numeric(frame["shares"], errors="coerce")
        frame["reference_price"] = pd.to_numeric(frame["reference_price"], errors="coerce")
        frame = frame[frame["symbol"].isin(etfs)]

    def row_at(symbol: str, day: date) -> pd.DataFrame:
        return frame[(frame["symbol"] == symbol) & (frame["trade_date"] == day)]

    items = []
    for symbol, name in etfs.items():
        daily = []
        for index, day in enumerate(days):
            prior_day = previous_day if index == 0 else days[index - 1]
            current = row_at(symbol, day)
            previous = row_at(symbol, prior_day)
            share_change = None
            estimated_amount = None
            reference_price = None
            if not current.empty and not previous.empty:
                current_row = current.iloc[-1]
                previous_row = previous.iloc[-1]
                if pd.notna(current_row["shares"]) and pd.notna(previous_row["shares"]):
                    share_change = _float(current_row["shares"] - previous_row["shares"])
                reference_price = _float(current_row["reference_price"])
                if share_change is not None and reference_price is not None:
                    estimated_amount = _float(share_change * reference_price)
            daily.append(
                {
                    "trade_date": day.isoformat(),
                    "share_change": share_change,
                    "estimated_amount": estimated_amount,
                    "reference_price": reference_price,
                }
            )
        amounts = [row["estimated_amount"] for row in daily]
        cumulative = (
            _float(sum(amounts))
            if len(amounts) == 3 and all(amount is not None for amount in amounts)
            else None
        )
        items.append(
            {
                "symbol": symbol,
                "name": name,
                "daily": daily,
                "cumulative_estimated_amount": cumulative,
            }
        )

    expected = len(etfs)
    complete = bool(items)
    for index, day in enumerate(days):
        values = [item["daily"][index] for item in items]
        changes = [row["share_change"] for row in values if row["share_change"] is not None]
        amounts = [row["estimated_amount"] for row in values if row["estimated_amount"] is not None]
        day_complete = len(changes) == expected and len(amounts) == expected
        complete = complete and day_complete
        result["days"].append(
            {
                "trade_date": day.isoformat(),
                "share_change": _float(sum(changes)) if changes else None,
                "estimated_amount": _float(sum(amounts)) if amounts else None,
                "covered_etfs": len(changes),
                "expected_etfs": expected,
                "is_complete": day_complete,
            }
        )
    if not frame.empty:
        result["status"] = "ready" if complete and len(days) == 3 else "partial"
    if result["status"] == "ready":
        result["cumulative_estimated_amount"] = _float(
            sum(row["estimated_amount"] for row in result["days"])
        )
    result["items"] = items
    return result


def _index_snapshot(data_dir: Path | str, trade_date: date) -> list[dict[str, Any]]:
    path = Path(data_dir) / "snapshots" / f"index_daily_{INDEX_CSI300}.parquet"
    if not path.exists():
        return []
    frame = pd.read_parquet(path)
    frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.date
    frame = frame[frame["trade_date"] <= trade_date].sort_values("trade_date").tail(20)
    if frame.empty:
        return []
    close = pd.to_numeric(frame["close"], errors="coerce")
    last = frame.iloc[-1]
    prev = frame.iloc[-2] if len(frame) > 1 else last
    pct = (float(last["close"]) / float(prev["close"]) - 1) if float(prev["close"]) else None
    history = [
        {"trade_date": row["trade_date"].isoformat(), "close": _float(row["close"])}
        for _, row in frame.iterrows()
    ]
    return [
        {
            "code": INDEX_CSI300,
            "name": "沪深300",
            "close": _float(last["close"]),
            "pct_change": _round(pct * 100 if pct is not None else None),
            "amount": _float(last["amount"]),
            "history": history,
            "close_series_mean": _round(close.mean()),
        }
    ]


# ---- 内部工具 ----


def _trend(curve: list[dict[str, Any]]) -> str:
    if len(curve) < 3:
        return "持平"
    recent = [item["limit_up"] for item in curve[-3:]]
    delta = recent[-1] - recent[0]
    if delta >= 3:
        return "升温"
    if delta <= -3:
        return "降温"
    return "持平"


def _stage(thermometer: float, trend: str) -> str:
    if thermometer < 20:
        return "冰点"
    if thermometer < 45:
        return "修复"
    if thermometer < 70:
        return "发酵"
    return "退潮" if trend == "降温" else "高潮"


def _breadth_score(breadth: dict[str, Any]) -> float | None:
    ratio = breadth.get("up_ratio")
    if ratio is None:
        return None
    return _clamp(ratio * 100)


def _margin_score(margin: dict[str, Any]) -> float | None:
    change = margin.get("change_pct")
    if change is None:
        return None
    return _clamp(50 + change * 100 * 2.5)


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return float(min(high, max(low, value)))


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if not np.isfinite(number) else number


def _round(value: Any, digits: int = 4) -> float | None:
    number = _float(value)
    return None if number is None else round(number, digits)
