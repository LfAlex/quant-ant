"""复盘模板与市场分析聚合（票 38）。

所有数据均来自本地表/本地 Parquet，不引入新数据源：
- 涨停复盘：limit_pool + trade_calendar
- 龙虎榜复盘：top_traders
- 爆量复盘：data/daily 日线
- 情绪复盘：limit_pool + 日线 + margin_trading_detail
- 市场分析：指数快照 Parquet + sw_industry_map + 日线
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
from psycopg.connection import Connection

from quant.core.db import require_row
from quant.core.jsonutil import jsonable
from quant.core.numeric import numeric_series
from quant.data.etf_share import CORE_ETFS, load_etf_shares
from quant.data.fund_flow import load_fund_flow
from quant.data.lhb_scope import reason_scope
from quant.data.seat_labels import seat_tag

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
        has_work_items = require_row(cur.fetchone())[0] is not None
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


# 上榜原因中的「连续三个交易日…累计」「严重异常期间…累计」披露的是
# 区间合计金额（可能跨多个交易日），不能与当日分时 / 当日成交额直接对应。
# 口径判定统一在 quant.data.lhb_scope.reason_scope（与入库 reason_scope 同源）。


def _scope_of_reasons(reasons: Any) -> str:
    """聚合一条席位/个股涉及的多种上榜原因：单日 / 多日累计 / 混合。"""
    scopes = {reason_scope(item) for item in reasons if item}
    if not scopes or scopes == {"单日"}:
        return "单日"
    if scopes == {"多日累计"}:
        return "多日累计"
    return "混合"


def _pick_primary_board(boards: list[dict[str, Any]]) -> dict[str, Any]:
    """同一股票多张榜时选代表榜：优先单日榜，其次净额绝对值最大的榜。"""
    return max(
        boards,
        key=lambda board: (board["reason_scope"] == "单日", abs(board["net_amount"])),
    )


def top_traders_review(
    conn: Connection, trade_date: date, *, top: int | None = None
) -> dict[str, Any]:
    """龙虎榜复盘：席位榜、机构/北向/游资分类、个股净买榜。

    同一股票同日可能命中多张榜（如日换手 + 连续三日累计），金额互不相同。
    个股榜 / 席位榜 / 分类统计按「代表榜」口径：优先单日榜，其次多日累计里
    净额绝对值最大的一张，避免同一股票多张榜重复累加；``rows`` 仍返回全部
    榜的席位流水，供个股下钻按上榜原因切换。
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, reason, seat_name, buy_amount, sell_amount, net_amount
            FROM top_traders WHERE trade_date = %s
            """,
            (trade_date,),
        )
        all_rows = cur.fetchall()
        symbols_in_rows = sorted({row[0] for row in all_rows})
        cur.execute("SELECT symbol, name FROM stock WHERE symbol = ANY(%s)", (symbols_in_rows,))
        names = {row[0]: row[1] for row in cur.fetchall()}

    boards: dict[tuple[str, str], dict[str, Any]] = {}
    summary_rows: dict[tuple[str, str], tuple[Any, Any, Any]] = {}
    seat_rows: dict[tuple[str, str], list[tuple[Any, ...]]] = defaultdict(list)
    for symbol, reason, seat_name, buy, sell, net in all_rows:
        reason_text = str(reason or "")
        key = (symbol, reason_text)
        boards.setdefault(
            key,
            {
                "symbol": symbol,
                "reason": reason_text,
                "reason_scope": reason_scope(reason_text),
                "buy_amount": 0.0,
                "sell_amount": 0.0,
                "net_amount": 0.0,
            },
        )
        if seat_name is None or str(seat_name).strip() == "":
            summary_rows[key] = (buy, sell, net)
            continue
        seat_rows[key].append((symbol, reason_text, str(seat_name), buy, sell, net))

    for key, board in boards.items():
        if key in summary_rows:
            buy, sell, net = summary_rows[key]
            board["buy_amount"] = _float(buy) or 0.0
            board["sell_amount"] = _float(sell) or 0.0
            board["net_amount"] = _float(net) or 0.0
        else:
            rows = seat_rows.get(key, [])
            board["buy_amount"] = sum(_float(row[3]) or 0.0 for row in rows)
            board["sell_amount"] = sum(_float(row[4]) or 0.0 for row in rows)
            board["net_amount"] = sum(_float(row[5]) or 0.0 for row in rows)

    boards_by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (symbol, _reason), board in boards.items():
        boards_by_symbol[symbol].append(board)
    primary = {symbol: _pick_primary_board(items) for symbol, items in boards_by_symbol.items()}

    seats: dict[str, dict[str, Any]] = {}
    categories: dict[str, dict[str, Any]] = {
        label: {"label": label, "rows": 0, "buy": 0.0, "sell": 0.0, "net": 0.0}
        for label in (SEAT_INSTITUTION, SEAT_NORTHBOUND, SEAT_HOT_MONEY)
    }
    raw: list[dict[str, Any]] = []
    primary_rows = 0
    for symbol, items in boards_by_symbol.items():
        chosen = primary[symbol]
        for board in items:
            for _symbol, reason, seat_name, buy, sell, net in seat_rows.get(
                (symbol, board["reason"]), []
            ):
                buy_f, sell_f, net_f = (
                    _float(buy) or 0.0,
                    _float(sell) or 0.0,
                    _float(net) or 0.0,
                )
                category = _seat_category(seat_name)
                tag, tag_type = seat_tag(seat_name)
                raw.append(
                    {
                        "symbol": symbol,
                        "name": names.get(symbol, ""),
                        "reason": reason,
                        "reason_scope": board["reason_scope"],
                        "seat_name": seat_name,
                        "category": category,
                        "seat_tag": tag,
                        "seat_tag_type": tag_type,
                        "buy_amount": buy_f,
                        "sell_amount": sell_f,
                        "net_amount": net_f,
                    }
                )
                if board["reason"] != chosen["reason"]:
                    continue
                primary_rows += 1
                seat = seats.setdefault(
                    seat_name,
                    {
                        "seat_name": seat_name,
                        "category": category,
                        "seat_tag": tag,
                        "seat_tag_type": tag_type,
                        "buy_amount": 0.0,
                        "sell_amount": 0.0,
                        "net_amount": 0.0,
                        "_reasons": set(),
                        "stock_details": {},
                    },
                )
                seat["buy_amount"] += buy_f
                seat["sell_amount"] += sell_f
                seat["net_amount"] += net_f
                if reason:
                    seat["_reasons"].add(reason)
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

                bucket = categories[category]
                bucket["rows"] += 1
                bucket["buy"] += buy_f
                bucket["sell"] += sell_f
                bucket["net"] += net_f

    symbols: dict[str, dict[str, Any]] = {}
    for symbol, board in primary.items():
        symbols[symbol] = {
            "symbol": symbol,
            "name": names.get(symbol, ""),
            "buy_amount": board["buy_amount"],
            "sell_amount": board["sell_amount"],
            "net_amount": board["net_amount"],
            "reason": board["reason"],
            "reasons": [item["reason"] for item in boards_by_symbol[symbol]],
            "reason_scope": board["reason_scope"],
            "board_count": len(boards_by_symbol[symbol]),
        }

    seat_ranking = []
    for seat in seats.values():
        details = sorted(
            seat.pop("stock_details").values(),
            key=lambda item: item["net_amount"],
            reverse=True,
        )
        reasons = seat.pop("_reasons")
        seat_ranking.append(
            {
                **seat,
                "symbols": len(details),
                "reason_scope": _scope_of_reasons(reasons),
                "bought_stocks": [item for item in details if item["buy_amount"] > 0],
                "sold_stocks": [item for item in details if item["sell_amount"] > 0],
            }
        )
    seat_ranking.sort(key=lambda item: item["net_amount"], reverse=True)
    symbol_ranking = list(symbols.values())
    symbol_ranking.sort(key=lambda item: item["net_amount"], reverse=True)
    if top is not None:
        seat_ranking = seat_ranking[:top]
        symbol_ranking = symbol_ranking[:top]

    summary = {
        "rows": primary_rows,
        "seats": len(seats),
        "symbols": len(symbols),
        "institution_net": _round(categories[SEAT_INSTITUTION]["net"]),
        "northbound_net": _round(categories[SEAT_NORTHBOUND]["net"]),
        "hot_money_net": _round(categories[SEAT_HOT_MONEY]["net"]),
    }
    return jsonable(
        {
            "trade_date": trade_date.isoformat(),
            "empty": not all_rows,
            "summary": summary,
            "seats": seat_ranking,
            "symbols": symbol_ranking,
            "categories": list(categories.values()),
            "rows": raw,
        }
    )


def stock_lhb_history(conn: Connection, symbol: str, *, limit: int = 20) -> dict[str, Any]:
    """单只个股的龙虎榜历史上榜记录（最近 limit 个交易日，日期倒序）。

    同一交易日可能命中多张榜，``items`` 每个日期一条：金额字段取代表榜
    （优先单日榜，其次净额绝对值最大的榜），``boards`` 列出当日全部榜的
    汇总与席位流水，供前端按上榜原因切换。行字段与口径与
    ``top_traders_review`` 一致。
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT trade_date FROM top_traders
            WHERE symbol = %s ORDER BY trade_date DESC LIMIT %s
            """,
            (symbol, limit),
        )
        days = [row[0] for row in cur.fetchall()]
        cur.execute("SELECT name FROM stock WHERE symbol = %s", (symbol,))
        name_row = cur.fetchone()
        name = str(name_row[0]) if name_row and name_row[0] else ""
        if not days:
            return jsonable(
                {"symbol": symbol, "name": name, "empty": True, "dates": [], "items": []}
            )
        cur.execute(
            """
            SELECT trade_date, reason, seat_name, buy_amount, sell_amount, net_amount
            FROM top_traders
            WHERE symbol = %s AND trade_date = ANY(%s)
            ORDER BY trade_date DESC, abs(net_amount) DESC NULLS LAST
            """,
            (symbol, days),
        )
        all_rows = cur.fetchall()

    boards: dict[tuple[date, str], dict[str, Any]] = {}
    summary_totals: dict[tuple[date, str], tuple[Any, Any, Any]] = {}
    for trade_date, reason, seat_name, buy, sell, net in all_rows:
        reason_text = str(reason or "")
        key = (trade_date, reason_text)
        boards.setdefault(
            key,
            {
                "reason": reason_text,
                "reason_scope": reason_scope(reason_text),
                "buy_amount": 0.0,
                "sell_amount": 0.0,
                "net_amount": 0.0,
                "rows": [],
            },
        )
        if seat_name is None or str(seat_name).strip() == "":
            summary_totals[key] = (buy, sell, net)
            continue
        seat_text = str(seat_name)
        tag, tag_type = seat_tag(seat_text)
        buy_f, sell_f, net_f = _float(buy) or 0.0, _float(sell) or 0.0, _float(net) or 0.0
        board = boards[key]
        board["buy_amount"] += buy_f
        board["sell_amount"] += sell_f
        board["net_amount"] += net_f
        board["rows"].append(
            {
                "symbol": symbol,
                "name": name,
                "reason": reason_text,
                "reason_scope": board["reason_scope"],
                "seat_name": seat_text,
                "category": _seat_category(seat_text),
                "seat_tag": tag,
                "seat_tag_type": tag_type,
                "buy_amount": buy_f,
                "sell_amount": sell_f,
                "net_amount": net_f,
            }
        )

    for key, (buy, sell, net) in summary_totals.items():
        board = boards.get(key)
        if board is None:
            continue
        board["buy_amount"] = _float(buy) or 0.0
        board["sell_amount"] = _float(sell) or 0.0
        board["net_amount"] = _float(net) or 0.0

    items = []
    for day in days:
        day_boards = [
            dict(board, trade_date=day.isoformat())
            for (board_day, _reason), board in boards.items()
            if board_day == day
        ]
        if not day_boards:
            continue
        day_boards.sort(
            key=lambda board: (
                board["reason_scope"] == "单日",
                abs(board["net_amount"]),
            ),
            reverse=True,
        )
        chosen = day_boards[0]
        items.append(
            {
                **chosen,
                "reasons": [board["reason"] for board in day_boards],
                "board_count": len(day_boards),
                "boards": day_boards,
            }
        )
    return jsonable(
        {
            "symbol": symbol,
            "name": name,
            "empty": not items,
            "dates": [item["trade_date"] for item in items],
            "items": items,
        }
    )


def _seat_category(seat_name: str) -> str:
    if "机构专用" in seat_name:
        return SEAT_INSTITUTION
    if "沪股通" in seat_name or "深股通" in seat_name:
        return SEAT_NORTHBOUND
    return SEAT_HOT_MONEY


# 复盘数据是「按交易日静态」的：收盘后当日结果不再变化，补跑历史也只会成批写入。
# 因此历史交易日给足缓存时长，当日给短 TTL 兜底；数据入库时由
# quant.api.review_cache.invalidate_review_cache() 主动清空，避免跨进程补数后读到旧值。
_FRAME_CACHE: dict[tuple[str, date, date], tuple[float, pd.DataFrame]] = {}
_FRAME_LOCK = threading.Lock()
_FRAME_TTL_STATIC = 3600.0
_FRAME_TTL_TODAY = 60.0
_FRAME_MAX_ENTRIES = 24
# 宽窗口一次覆盖约 20 个交易日，让涨停/爆量/情绪/市场分析共用同一次 Parquet 扫描。
_REVIEW_WINDOW_DAYS = 45


def _frame_ttl(end: date) -> float:
    return _FRAME_TTL_TODAY if end >= date.today() else _FRAME_TTL_STATIC


def _slice_frame(frame: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    if frame.empty:
        return frame.copy()
    dates = pd.to_datetime(frame["date"]).dt.date
    return cast(pd.DataFrame, frame[(dates >= start) & (dates <= end)]).copy()


def load_recent_daily(data_dir: Path | str, start: date, end: date) -> pd.DataFrame:
    """读取本地日线（不复权原始列），限定日期区间。

    命中规则：同 key 直接复用；否则若已有更宽的缓存窗口完整覆盖 [start, end]，
    返回其切片。锁内回源可避免复盘页 4 个并发请求同时全量扫盘（惊群）。
    """
    root = Path(data_dir).resolve()
    root_key = str(root)
    key = (root_key, start, end)
    now = time.monotonic()
    with _FRAME_LOCK:
        cached = _FRAME_CACHE.get(key)
        if cached is not None and now - cached[0] < _frame_ttl(end):
            return cached[1].copy()
        for (cached_root, cached_start, cached_end), (stamp, frame) in _FRAME_CACHE.items():
            if (
                cached_root == root_key
                and cached_start <= start
                and end <= cached_end
                and now - stamp < _frame_ttl(cached_end)
            ):
                return _slice_frame(frame, start, end)
        frame = _scan_daily(root, start, end)
        _FRAME_CACHE[key] = (time.monotonic(), frame)
        if len(_FRAME_CACHE) > _FRAME_MAX_ENTRIES:
            for stale_key in sorted(_FRAME_CACHE, key=lambda item: _FRAME_CACHE[item][0])[
                : len(_FRAME_CACHE) - _FRAME_MAX_ENTRIES
            ]:
                _FRAME_CACHE.pop(stale_key, None)
        return frame.copy()


def review_frame(data_dir: Path | str, trade_date: date) -> pd.DataFrame:
    """复盘页共用宽窗口截面：所有模板使用同一个缓存 key，全市场只读一次盘。"""
    start = trade_date - timedelta(days=_REVIEW_WINDOW_DAYS)
    return load_recent_daily(data_dir, start, trade_date)


def _review_window_frame(data_dir: Path | str, start: date, trade_date: date) -> pd.DataFrame:
    """从共用宽窗口截面切出调用方真正需要的 [start, trade_date]。"""
    return _slice_frame(review_frame(data_dir, trade_date), start, trade_date)


def invalidate_frame_cache() -> int:
    """主动清空日线截面缓存（复盘数据补采后调用），返回清理条数。"""
    with _FRAME_LOCK:
        count = len(_FRAME_CACHE)
        _FRAME_CACHE.clear()
        return count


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
            window = cast(pd.DataFrame, frame[(dates >= start) & (dates <= end)]).copy()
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
    min_turnover_rate: float = 0.02,
    min_history_days: int = 3,
) -> dict[str, Any]:
    """爆量复盘：量比×涨幅、换手异常。"""
    days = trading_days(conn, trade_date, 6)
    if not days or days[-1] != trade_date:
        days = [*days, trade_date]
    start = days[0]
    frame = _review_window_frame(data_dir, start, trade_date)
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
    turnover_days = history.groupby("symbol")["turnover_rate"].count()

    latest = latest.set_index("symbol")
    latest["vol_ratio_5"] = latest["volume"] / vol_mean.reindex(latest.index)
    latest["amount_ratio_5"] = latest["amount"] / amount_mean.reindex(latest.index)
    latest["turnover_ratio_5"] = latest["turnover_rate"] / turnover_mean.reindex(latest.index)
    latest["turnover_valid_days"] = turnover_days.reindex(latest.index).fillna(0)
    pct = numeric_series(latest["pct_change"])
    latest["score"] = (latest["vol_ratio_5"] * pct).where(pct.notna())

    valid = cast(pd.DataFrame, latest[np.isfinite(latest["vol_ratio_5"])]).copy()
    # 入榜名单仍按各自规则的主指标取前 N，只在名单内按「入榜规则优先级」重排展示，
    # 不改变哪些股票入榜。优先级从高到低：核心门槛达标 → 价格方向配合 → 主指标强度。
    burst = (
        cast(pd.DataFrame, valid[valid["score"].notna()])
        .sort_values("score", ascending=False)
        .head(top)
        .reset_index()
        .rename(columns={"index": "symbol"})
    )
    # 换手榜要求绝对换手率不过低，且近 5 日有足够有效样本，避免停牌/空数据放大倍数虚高
    turnover_valid = cast(
        pd.DataFrame,
        valid[
            np.isfinite(valid["turnover_ratio_5"])
            & (valid["turnover_rate"] >= min_turnover_rate)
            & (valid["turnover_valid_days"] >= min_history_days)
        ],
    )
    turnover = (
        turnover_valid.sort_values("turnover_ratio_5", ascending=False)
        .head(top)
        .reset_index()
        .rename(columns={"index": "symbol"})
    )

    # 爆量榜优先级：量比达标(≥阈值)且放量上涨 > 量比达标 > 温和放量(量比未达标) > 其他
    burst["_pct"] = numeric_series(burst["pct_change"])
    burst_vol_ok = burst["vol_ratio_5"] >= ratio_threshold
    burst_up = burst["_pct"] > 0
    burst["priority"] = np.select(
        [burst_vol_ok & burst_up, burst_vol_ok, burst_up],
        [0, 1, 2],
        default=3,
    )
    burst = burst.sort_values(
        ["priority", "score", "vol_ratio_5", "amount"],
        ascending=[True, False, False, False],
        kind="mergesort",
    ).reset_index(drop=True)

    # 换手异常榜优先级：换手比达标(≥阈值)且上涨 > 换手比达标 > 换手偏高(未达放大倍数)
    turnover["_pct"] = numeric_series(turnover["pct_change"])
    turnover_ratio_ok = turnover["turnover_ratio_5"] >= ratio_threshold
    turnover_up = turnover["_pct"] > 0
    turnover["priority"] = np.select(
        [turnover_ratio_ok & turnover_up, turnover_ratio_ok],
        [0, 1],
        default=2,
    )
    turnover = turnover.sort_values(
        ["priority", "turnover_ratio_5", "turnover_rate", "amount"],
        ascending=[True, False, False, False],
        kind="mergesort",
    ).reset_index(drop=True)

    BURST_LABELS = {0: "量价齐升", 1: "放量异动", 2: "温和放量", 3: "观察"}
    TURNOVER_LABELS = {0: "换手放大·上涨", 1: "换手放大·异动", 2: "换手偏高"}

    def _rows(table: pd.DataFrame, labels: dict[int, str]) -> list[dict[str, Any]]:
        return [
            {
                "rank": position,
                "priority": int(row["priority"]),
                "priority_label": labels.get(int(row["priority"]), "观察"),
                "symbol": row["symbol"],
                "pct_change": _round(row.get("pct_change")),
                "vol_ratio_5": _round(row.get("vol_ratio_5"), 3),
                "amount_ratio_5": _round(row.get("amount_ratio_5"), 3),
                "turnover_ratio_5": _round(row.get("turnover_ratio_5"), 3),
                "turnover_rate": _round(row.get("turnover_rate")),
                "amount": _float(row.get("amount")),
                "score": _round(row.get("score"), 3),
            }
            for position, (_, row) in enumerate(table.iterrows(), start=1)
        ]

    above = int((valid["vol_ratio_5"] >= ratio_threshold).sum())
    summary = {
        "symbols": int(len(valid)),
        "above_threshold": above,
        "ratio_threshold": ratio_threshold,
        "min_turnover_rate": min_turnover_rate,
        "min_history_days": min_history_days,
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
            "burst": _rows(burst, BURST_LABELS),
            "turnover": _rows(turnover, TURNOVER_LABELS),
            "stats": stats,
        }
    )


MARKET_VOLUME_GROUPS = ("沪深京", "沪深", "上证", "北证", "创业板", "科创板")


def market_volume(
    conn: Connection,
    data_dir: Path | str,
    start: date,
    end: date,
) -> dict[str, Any]:
    """按板块聚合每日成交额（亿元），供市场量能页绘制趋势柱状图。

    口径：沪深京=全市场；沪深=SH+SZ；上证=SH（含科创板）；北证=BJ；
    创业板=SZ 创业板；科创板=SH 科创板。各组之间有包含关系，不做互斥拆分。
    """
    empty_series = {key: [] for key in MARKET_VOLUME_GROUPS}
    with conn.cursor() as cur:
        cur.execute("SELECT symbol, exchange, board FROM stock")
        sectors = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
    frame = load_recent_daily(data_dir, start, end)
    if frame.empty:
        return jsonable(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "dates": [],
                "series": empty_series,
                "unit": "亿元",
            }
        )

    frame = frame.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce").dt.date
    frame["amount"] = numeric_series(frame["amount"]).fillna(0.0)
    frame = frame.dropna(subset=["date"])

    pieces: list[pd.DataFrame] = []
    for symbol, part in frame.groupby("symbol"):
        if symbol not in sectors:
            continue
        exchange, board = sectors[symbol]
        groups = ["沪深京"]
        if exchange in ("SH", "SZ"):
            groups.append("沪深")
        if exchange == "SH":
            groups.append("上证")
        if exchange == "BJ":
            groups.append("北证")
        if board == "创业板":
            groups.append("创业板")
        if board == "科创板":
            groups.append("科创板")
        daily = cast(pd.Series, part.groupby("date")["amount"].sum()) / 1e8
        pieces.append(pd.DataFrame({group: daily for group in groups}))

    if not pieces:
        return jsonable(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "dates": [],
                "series": empty_series,
                "unit": "亿元",
            }
        )
    totals = pd.concat(pieces).groupby(level=0).sum().fillna(0).round(2).sort_index()
    dates = [cast(date, day).isoformat() for day in totals.index]
    series = {
        group: [float(value) for value in totals[group].tolist()] for group in MARKET_VOLUME_GROUPS
    }
    return jsonable(
        {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "dates": dates,
            "series": series,
            "unit": "亿元",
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
        frame = _review_window_frame(data_dir, trade_date, trade_date)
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
    pct = numeric_series(frame["pct_change"]).dropna()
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
        "total_amount": _float(numeric_series(frame["amount"]).sum()),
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
    frame = _review_window_frame(data_dir, trade_date, trade_date)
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
    frame = cast(pd.DataFrame, frame[frame["symbol"].isin(mapping)])
    frame["industry"] = cast(pd.Series, frame["symbol"]).map(mapping)
    frame["pct_change"] = numeric_series(frame["pct_change"])
    frame["amount"] = numeric_series(frame["amount"])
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
        frame = pd.DataFrame(
            columns=pd.Index(["trade_date", "symbol", "main_net_amount", "source"])
        )
    else:
        frame = frame.copy()
        frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.date
        frame["symbol"] = frame["symbol"].astype(str)
        frame["main_net_amount"] = numeric_series(frame["main_net_amount"])
        frame = cast(
            pd.DataFrame,
            frame[
                frame["trade_date"].isin(days)
                & frame["symbol"].isin(mapping)
                & frame["main_net_amount"].notna()
            ],
        )

    sources = sorted(str(value) for value in frame["source"].dropna().unique())
    result["source"] = sources[0] if len(sources) == 1 else None
    day_ready: dict[date, bool] = {}
    day_frames: dict[date, pd.DataFrame] = {}
    for day in days:
        day_frame = cast(pd.DataFrame, frame[frame["trade_date"] == day])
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
            industry_frame = cast(
                pd.DataFrame, day_frames[day][day_frames[day]["symbol"].isin(list(symbols))]
            )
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
            columns=pd.Index(
                ["trade_date", "symbol", "name", "shares", "reference_price", "source"]
            )
        )
    else:
        frame = frame.copy()
        frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.date
        frame["symbol"] = frame["symbol"].astype(str)
        frame["shares"] = numeric_series(frame["shares"])
        frame["reference_price"] = numeric_series(frame["reference_price"])
        frame = cast(pd.DataFrame, frame[frame["symbol"].isin(etfs)])

    def row_at(symbol: str, day: date) -> pd.DataFrame:
        return cast(pd.DataFrame, frame[(frame["symbol"] == symbol) & (frame["trade_date"] == day)])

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
    frame = (
        cast(pd.DataFrame, frame[frame["trade_date"] <= trade_date])
        .sort_values("trade_date")
        .tail(20)
    )
    if frame.empty:
        return []
    close = numeric_series(frame["close"])
    last = frame.iloc[-1]
    prev = frame.iloc[-2] if len(frame) > 1 else last
    pct = (float(last["close"]) / float(prev["close"]) - 1) if float(prev["close"]) else None
    history = [
        {"trade_date": cast(date, row["trade_date"]).isoformat(), "close": _float(row["close"])}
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
