"""决策仪表盘（票 61）：把库里已有证据按「一只票一张卡」组装成确定性结论。

不调用 LLM、不新增外部数据源；每个字段都带 `source_refs` 指回表/列/日期。
LLM 主导分析在票 64 另起一层，只消费本模块的输出契约。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from psycopg.connection import Connection

from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.core.numeric import numeric_series
from quant.core.version import code_version
from quant.data.events import EventConflict, classify_coverage, list_conflicts
from quant.data.lhb_scope import reason_scope
from quant.data.news.store import day_window, load_news_by_symbols
from quant.factor.storage import load_factor_values
from quant.market_review import limit_up_review, market_overview, top_traders_review
from quant.pipeline.freshness import (
    check_factors,
    check_signals,
    run_event_gate,
)

CONCLUSION_FOCUS = "关注"
CONCLUSION_WATCH = "观望"
CONCLUSION_AVOID = "回避"
CONCLUSIONS = (CONCLUSION_FOCUS, CONCLUSION_WATCH, CONCLUSION_AVOID)

TREND_BULL = "多头"
TREND_RANGE = "震荡"
TREND_BEAR = "空头"
TREND_UNKNOWN = "未知"

RISK_HIGH = "high"
RISK_MEDIUM = "medium"
RISK_LOW = "low"

_EVENT_WINDOW_DAYS = 30
_LEVEL_LOOKBACK = 20
_TREND_SHORT = 20
_TREND_LONG = 60
_STOP_BUFFER = 0.05
_TARGET_R = 2.0
_FOCUS_PERCENTILE = 80.0


@dataclass(frozen=True)
class DecisionSettings:
    """确定性规则参数（全部有默认值，单测可直接覆盖）。"""

    level_lookback: int = _LEVEL_LOOKBACK
    trend_short: int = _TREND_SHORT
    trend_long: int = _TREND_LONG
    stop_buffer: float = _STOP_BUFFER
    target_r_multiple: float = _TARGET_R
    focus_percentile: float = _FOCUS_PERCENTILE
    event_window_days: int = _EVENT_WINDOW_DAYS
    news_window_days: int = 3
    news_limit: int = 5


def build_decision(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    settings: DecisionSettings | None = None,
    *,
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """生成某交易日的决策仪表盘（无信号日返回 cards=[]，不抛异常）。"""
    rules = settings or DecisionSettings()
    root = Path(data_dir)
    stamp = generated_at or datetime.now().astimezone()

    signal_rows = _load_signal_rows(conn, trade_date)
    strategies = _strategy_list(signal_rows)
    symbols = list(dict.fromkeys(row["symbol"] for row in signal_rows))
    ranks = _ranks_by_strategy(signal_rows)

    stock_info = _stock_info(conn, symbols)
    status = _status_info(conn, symbols, trade_date)
    delisting = _delisting_info(conn, symbols, trade_date)
    pools = _limit_pool(conn, symbols, trade_date)
    traders = _top_traders(conn, symbols, trade_date)
    events = _corporate_events(conn, symbols, trade_date, rules.event_window_days)
    categories = _factor_categories(conn, _contribution_factors(signal_rows))
    pending_events = _coverage_pending(conn, symbols)
    conflicts = _conflicts_by_symbol(conn, symbols)
    news = _news_by_symbol(conn, symbols, trade_date, rules)
    percentiles = _factor_percentiles(root, trade_date, signal_rows, symbols)

    gates, event_failed, event_global, factor_failed = _data_quality(
        conn, root, trade_date, symbols
    )

    cards = [
        _build_card(
            row,
            rank=ranks[(row["strategy_id"], row["symbol"])],
            bars=_read_bars(root, row["symbol"], trade_date),
            stock=stock_info.get(row["symbol"], {}),
            status=status.get(row["symbol"]),
            delisting=delisting.get(row["symbol"]),
            pool=pools.get(row["symbol"], []),
            trader=traders.get(row["symbol"]),
            events=events.get(row["symbol"], []),
            categories=categories,
            percentiles=percentiles.get(row["symbol"], {}),
            conflicts=conflicts.get(row["symbol"], []),
            news=news.get(row["symbol"], []) + news.get(None, []),
            event_pending=row["symbol"] in pending_events,
            trade_date=trade_date,
            rules=rules,
        )
        for row in signal_rows
    ]

    degraded: list[str] = []
    for card in cards:
        reasons = _degraded_reasons(card, event_failed, factor_failed, event_global=event_global)
        if reasons:
            card["degraded_reasons"] = reasons
            degraded.append(card["symbol"])

    payload = {
        "trade_date": trade_date.isoformat(),
        "generated_at": stamp.isoformat(timespec="seconds"),
        "market": _market_section(conn, root, trade_date),
        "strategies": strategies,
        "cards": cards,
        "data_quality": {
            "gates": gates,
            "degraded_cards": list(dict.fromkeys(degraded)),
        },
    }
    return jsonable(payload)


def save_decision(conn: Connection, payload: dict[str, Any]) -> bool:
    """幂等落库：content_hash 不变则不刷新 generated_at。返回是否发生了写入。"""
    trade_date = date.fromisoformat(str(payload["trade_date"]))
    content_hash = decision_content_hash(payload)
    generated_at = datetime.fromisoformat(str(payload["generated_at"]))
    version = code_version()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT content_hash FROM decision_report WHERE trade_date = %s",
            (trade_date,),
        )
        row = cur.fetchone()
        if row is not None and str(row[0]) == content_hash:
            return False
        # 内容变化时先留快照：同一天重算得到不同结论也保留旧版本，便于回溯。
        cur.execute(
            """
            INSERT INTO decision_report_history
              (trade_date, payload, content_hash, code_version, generated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (trade_date, content_hash) DO NOTHING
            """,
            (
                trade_date,
                json.dumps(payload, ensure_ascii=False),
                content_hash,
                version,
                generated_at,
            ),
        )
        cur.execute(
            """
            INSERT INTO decision_report
              (trade_date, payload, content_hash, code_version, generated_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (trade_date) DO UPDATE SET
              payload = EXCLUDED.payload,
              content_hash = EXCLUDED.content_hash,
              code_version = EXCLUDED.code_version,
              generated_at = EXCLUDED.generated_at
            """,
            (
                trade_date,
                json.dumps(payload, ensure_ascii=False),
                content_hash,
                version,
                generated_at,
            ),
        )
    # 决策报告自动进研究档案：内容哈希去重，同日重算保留旧档案。
    from quant.research.store import archive_decision

    archive_decision(conn, payload)
    return True


def decision_content_hash(payload: dict[str, Any]) -> str:
    """内容哈希：排除 generated_at，保证同一份数据重算结果稳定。"""
    body = {key: value for key, value in payload.items() if key != "generated_at"}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_decision(conn: Connection, trade_date: date) -> dict[str, Any] | None:
    """读取某日仪表盘；无记录返回 None。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT payload FROM decision_report WHERE trade_date = %s",
            (trade_date,),
        )
        row = cur.fetchone()
    return _as_payload(row[0]) if row is not None else None


def decision_history(conn: Connection, limit: int = 30) -> list[dict[str, Any]]:
    """最近若干期摘要：trade_date / cards 数 / degraded 数 / 结论分布。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, payload FROM decision_report
            ORDER BY trade_date DESC LIMIT %s
            """,
            (max(1, int(limit)),),
        )
        rows = cur.fetchall()
    history: list[dict[str, Any]] = []
    for trade_date, raw in rows:
        payload = _as_payload(raw)
        cards = payload.get("cards") or []
        quality = payload.get("data_quality") or {}
        counts = {name: 0 for name in CONCLUSIONS}
        for card in cards:
            conclusion = str(card.get("conclusion") or "")
            if conclusion in counts:
                counts[conclusion] += 1
        history.append(
            {
                "trade_date": str(trade_date),
                "cards": len(cards),
                "degraded": len(quality.get("degraded_cards") or []),
                "focus": counts[CONCLUSION_FOCUS],
                "watch": counts[CONCLUSION_WATCH],
                "avoid": counts[CONCLUSION_AVOID],
            }
        )
    return history


def summarize_decision(payload: dict[str, Any], *, limit: int = 10) -> list[str]:
    """给通知通道/链路明细用的纯文本摘要。"""
    cards = payload.get("cards") or []
    counts = {name: 0 for name in CONCLUSIONS}
    for card in cards:
        conclusion = str(card.get("conclusion") or "")
        if conclusion in counts:
            counts[conclusion] += 1
    lines = [
        f"决策仪表盘 {payload.get('trade_date')}：{len(cards)} 只"
        f"（关注 {counts[CONCLUSION_FOCUS]} / 观望 {counts[CONCLUSION_WATCH]}"
        f" / 回避 {counts[CONCLUSION_AVOID]}）"
    ]
    quality = payload.get("data_quality") or {}
    failed = [gate for gate in quality.get("gates") or [] if gate.get("status") in ("warn", "fail")]
    for gate in failed:
        detail = gate.get("detail") or {}
        text = detail.get("detail") if isinstance(detail, dict) else detail
        lines.append(f"门禁 {gate.get('name')}: {gate.get('status')}｜{text}")
    ranking = sorted(
        cards,
        key=lambda item: (
            CONCLUSIONS.index(item["conclusion"]) if item.get("conclusion") in CONCLUSIONS else 9,
            -(item.get("score_percentile") or 0),
        ),
    )
    for card in ranking[:limit]:
        levels = card.get("levels") or {}
        parts = [
            f"[{card.get('conclusion')}] {card.get('symbol')} {card.get('name') or ''}".rstrip(),
            f"分位 {_fmt(card.get('score_percentile'))}",
            f"趋势 {card.get('trend')}",
        ]
        if levels.get("entry") is not None:
            parts.append(f"入场 {_fmt(levels['entry'])}")
        if levels.get("stop") is not None:
            parts.append(f"止损 {_fmt(levels['stop'])}")
        if levels.get("target") is not None:
            parts.append(f"目标 {_fmt(levels['target'])}")
        lines.append("- " + "｜".join(parts))
    if len(ranking) > limit:
        lines.append(f"- …另有 {len(ranking) - limit} 只")
    degraded = quality.get("degraded_cards") or []
    if degraded:
        lines.append(f"降级卡片 {len(degraded)} 只：{'、'.join(degraded[:8])}")
    return lines


# ---- 卡片组装 ----


def _build_card(
    row: dict[str, Any],
    *,
    rank: int,
    bars: pd.DataFrame | None,
    stock: dict[str, Any],
    status: dict[str, Any] | None,
    delisting: dict[str, Any] | None,
    pool: list[dict[str, Any]],
    trader: dict[str, Any] | None,
    events: list[dict[str, Any]],
    news: list[dict[str, Any]],
    categories: dict[str, str],
    percentiles: dict[str, float],
    conflicts: list[EventConflict],
    event_pending: bool,
    trade_date: date,
    rules: DecisionSettings,
) -> dict[str, Any]:
    symbol = row["symbol"]
    missing: list[str] = ["news"]
    risks: list[dict[str, Any]] = []
    catalysts: list[dict[str, Any]] = []
    source_refs: list[str] = [
        f"strategy_signal:{symbol}@{trade_date.isoformat()}",
        f"strategy_config:{row['strategy_id']}@v{row['version']}",
    ]

    if not stock:
        missing.append("stock")
    else:
        source_refs.append(f"stock:{symbol}")

    if status is None:
        missing.append("stock_status")
    else:
        source_refs.append(f"stock_status:{symbol}@{trade_date.isoformat()}")
        if int(status.get("is_st") or 0):
            risks.append(_risk("ST", "标的状态为 ST", RISK_HIGH, [f"stock_status:{symbol}@#is_st"]))
        if int(status["tradestatus"] if status.get("tradestatus") is not None else 1) == 0:
            risks.append(
                _risk(
                    "SUSPENDED",
                    "当日停牌",
                    RISK_HIGH,
                    [f"stock_status:{symbol}@#tradestatus"],
                )
            )

    if delisting is not None:
        source_refs.append(f"delisting_info:{symbol}")
        risks.append(
            _risk(
                "DELISTING",
                f"退市整理（退市日 {delisting['delist_date']}）",
                RISK_HIGH,
                [f"delisting_info:{symbol}#delist_date"],
            )
        )

    for item in pool:
        ref = f"limit_pool:{symbol}@{trade_date.isoformat()}#{item['pool_type']}"
        source_refs.append(ref)
        boards = item.get("consec_boards") or 1
        if item["pool_type"] == "zb":
            risks.append(_risk("LIMIT_BREAK", "盘中炸板", RISK_MEDIUM, [ref]))
        elif item["pool_type"] == "zt":
            risks.append(_risk("LIMIT_UP", f"{boards} 连板，次日追高风险", RISK_MEDIUM, [ref]))
            catalysts.append(_catalyst("LIMIT_UP", f"涨停（{boards} 连板）", [ref]))

    if trader is not None:
        ref = f"top_traders:{symbol}@{trade_date.isoformat()}#net_amount"
        source_refs.append(ref)
        net = trader.get("net_amount")
        if net is not None and float(net) > 0:
            catalysts.append(_catalyst("LHB_NET_BUY", f"龙虎榜净买入 {_money(net)}", [ref]))
        inst = trader.get("institution_net")
        if inst is not None and float(inst) > 0:
            catalysts.append(_catalyst("LHB_INSTITUTION", f"机构席位净买入 {_money(inst)}", [ref]))

    for item in events:
        ref = f"corporate_event:{symbol}@{item['ex_date']}#{item['event_type']}"
        source_refs.append(ref)
        catalysts.append(_catalyst("EVENT_DIVIDEND", _event_text(item), [ref]))

    news_list = _news_evidence(news, limit=rules.news_limit)
    if news_list:
        # 有新闻才摘掉 missing：没抓过/没抓到就必须继续显示 news 缺，不能写空列表冒充已覆盖
        missing = [item for item in missing if item != "news"]
        source_refs.extend(item["ref"] for item in news_list)

    contributions = row.get("factor_contributions") or {}
    for name, value in sorted(contributions.items()):
        category = categories.get(name)
        if category not in {"sector", "institution", "capital", "alt"}:
            continue
        if value is None or float(value) <= 0:
            continue
        ref = f"factor:{name}@{trade_date.isoformat()}"
        source_refs.append(ref)
        catalysts.append(
            _catalyst(
                f"FACTOR_{category.upper()}",
                f"{name} 正向贡献 {float(value):.4f}",
                [ref],
            )
        )

    for conflict in conflicts:
        ref = (
            f"corporate_event_source:{symbol}@{conflict.ex_date.isoformat()}"
            f"#{conflict.event_type}.{conflict.field}"
        )
        source_refs.append(ref)
        observed = "/".join(
            f"{source or '?'}={value}" for source, value in sorted(conflict.observed.items())
        )
        risks.append(
            _risk(
                "EVENT_CONFLICT",
                f"除权事件双源分歧未裁决（{conflict.event_type}.{conflict.field}={observed}）",
                RISK_HIGH,
                [ref],
            )
        )

    if event_pending:
        missing.append("events_coverage")
        source_refs.append(f"corporate_event_attempt:{symbol}")
        risks.append(
            _risk(
                "EVENT_COVERAGE",
                "事件抓取台账没有确定答复，无法确认是否分红",
                RISK_HIGH,
                [f"corporate_event_attempt:{symbol}"],
            )
        )

    trend, close = _trend(bars, rules)
    levels = _levels(row, bars, trade_date, rules, missing)
    if trend == TREND_UNKNOWN:
        if bars is None or len(bars) < rules.trend_short:
            missing.append("price_history_20")
        if bars is None or len(bars) < rules.trend_long:
            missing.append("price_history_60")
    if bars is None:
        missing.append("daily")
    else:
        source_refs.append(f"daily:{symbol}@{trade_date.isoformat()}")

    hit_stats = {
        "entry_date": _iso(row.get("entry_date")),
        "entry_price": _num(row.get("entry_price")),
        "entry_deferred_days": row.get("entry_deferred_days"),
        "hit_summary": row.get("hit_summary"),
    }
    if hit_stats["hit_summary"] is None:
        missing.append("hit_summary")

    factor_percentiles = dict(sorted(percentiles.items()))
    card_missing_factors = [
        f"factor:{name}" for name in sorted(contributions) if name not in factor_percentiles
    ]
    missing.extend(card_missing_factors)

    high = [item for item in risks if item["severity"] == RISK_HIGH]
    medium = [item for item in risks if item["severity"] == RISK_MEDIUM]
    score_percentile = _percentile(rank, row)
    if high:
        conclusion = CONCLUSION_AVOID
    elif medium:
        conclusion = CONCLUSION_WATCH
    elif score_percentile >= rules.focus_percentile:
        conclusion = CONCLUSION_FOCUS
    else:
        conclusion = CONCLUSION_WATCH

    checklist = _checklist(row, levels, pool, risks)
    if row.get("confirm_rules"):
        source_refs.append(f"strategy_signal:{symbol}@confirm_rules")

    return {
        "symbol": symbol,
        "name": stock.get("name", ""),
        "board": stock.get("board", ""),
        "strategy_id": row["strategy_id"],
        "strategy_name": row["name"],
        "strategy_version": row["version"],
        "rank": rank,
        "weight": _num(row.get("weight")),
        "score": _num(row.get("score")),
        "score_percentile": score_percentile,
        "conclusion": conclusion,
        "trend": trend,
        "close": close,
        "levels": levels,
        "risks": risks,
        "catalysts": catalysts,
        "checklist": checklist,
        "evidence": {
            "factor_percentiles": factor_percentiles,
            "events": [_event_evidence(item) for item in events],
            "news": news_list,
            "hit_stats": hit_stats,
        },
        "source_refs": list(dict.fromkeys(source_refs)),
        "missing": list(dict.fromkeys(missing)),
    }


def _trend(bars: pd.DataFrame | None, rules: DecisionSettings) -> tuple[str, float | None]:
    if bars is None or bars.empty:
        return TREND_UNKNOWN, None
    closes = numeric_series(bars["close"])
    if closes.isna().any():
        return TREND_UNKNOWN, None
    close = float(closes.iloc[-1])
    # 均线算不出来不代表收盘价不存在：新股也要能看今天多少钱
    if len(closes) < rules.trend_long:
        return TREND_UNKNOWN, close
    short = float(closes.tail(rules.trend_short).mean())
    long = float(closes.tail(rules.trend_long).mean())
    if close > short > long:
        return TREND_BULL, close
    if close < short < long:
        return TREND_BEAR, close
    return TREND_RANGE, close


def _levels(
    row: dict[str, Any],
    bars: pd.DataFrame | None,
    trade_date: date,
    rules: DecisionSettings,
    missing: list[str],
) -> dict[str, Any]:
    entry = _num(row.get("entry_price"))
    low: float | None = None
    if bars is not None and len(bars) >= rules.level_lookback and "low" in bars.columns:
        lows = numeric_series(bars["low"].tail(rules.level_lookback)).dropna()
        if not lows.empty:
            low = float(lows.min())
    if entry is None:
        missing.append("entry_price")
    stop = None
    if entry is not None and low is not None:
        stop = round(min(low, entry * (1 - rules.stop_buffer)), 4)
    target = None
    if entry is not None and stop is not None:
        target = round(entry + rules.target_r_multiple * (entry - stop), 4)
    basis_parts = [f"entry=signal.entry_price@{trade_date.isoformat()}"]
    if low is not None:
        basis_parts.append(
            f"stop=min({rules.level_lookback}日低点, entry×{1 - rules.stop_buffer:.2f})"
        )
    else:
        basis_parts.append(f"stop 缺 {rules.level_lookback} 日低点")
    if target is not None:
        basis_parts.append(f"target=entry+{rules.target_r_multiple:g}R")
    else:
        basis_parts.append("target 缺 entry/stop")
    return {
        "entry": entry,
        "stop": stop,
        "target": target,
        "basis": "；".join(basis_parts),
    }


def _checklist(
    row: dict[str, Any],
    levels: dict[str, Any],
    pool: list[dict[str, Any]],
    risks: list[dict[str, Any]],
) -> list[str]:
    items: list[str] = []
    entry = levels.get("entry")
    stop = levels.get("stop")
    target = levels.get("target")
    if entry is not None:
        items.append(f"开盘价高于 {_fmt(entry * 1.03)}（entry×1.03）放弃追价")
    if stop is not None:
        items.append(f"收盘跌破 {_fmt(stop)} 当日不补仓")
    if target is not None:
        items.append(f"触及 {_fmt(target)} 分批止盈")
    if any(item.get("pool_type") == "zt" for item in pool):
        items.append("涨停开盘不挂市价单，等回封确认")
    if any(item["severity"] == RISK_HIGH for item in risks):
        items.append("高风险未解除前不新开仓")
    if row.get("confirm_rules"):
        items.append("次日确认条件触发后再执行")
    weight = _num(row.get("weight"))
    if weight:
        items.append(f"单票仓位不超过 {weight * 100:.1f}%")
    if not items:
        items.append("无可用价位，先补齐数据再决策")
    return items


def _percentile(rank: int, row: dict[str, Any]) -> float:
    total = int(row.get("_count") or 1)
    return round(100.0 * (total - rank + 1) / total, 1)


def _degraded_reasons(
    card: dict[str, Any],
    event_failed: bool,
    factor_failed: bool,
    *,
    event_global: bool = False,
) -> list[str]:
    reasons: list[str] = []
    missing = set(card.get("missing") or [])
    # 事件台账整体不新鲜时，每张卡的「有没有分红」都不可信，不分标的挑
    global_event = event_global
    if global_event or (
        event_failed
        and (
            "events_coverage" in missing
            or any(item["code"] == "EVENT_CONFLICT" for item in card.get("risks") or [])
        )
    ):
        reasons.append("event_freshness")
    if factor_failed and any(item.startswith("factor:") for item in missing):
        reasons.append("factors")
    return reasons


# ---- 数据读取 ----


def _load_signal_rows(conn: Connection, trade_date: date) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT ss.strategy_id, sc.name, sc.version, ss.symbol, ss.score, ss.weight,
                   ss.reason_codes, ss.factor_contributions, ss.confirm_rules,
                   ss.entry_date, ss.entry_price, ss.entry_deferred_days, ss.hit_summary
            FROM strategy_signal ss
            JOIN strategy_config sc ON sc.strategy_id = ss.strategy_id
            WHERE ss.trade_date = %s
            ORDER BY ss.strategy_id, ss.score DESC NULLS LAST, ss.symbol
            """,
            (trade_date,),
        )
        rows = cur.fetchall()
    return [
        {
            "strategy_id": int(row[0]),
            "name": str(row[1]),
            "version": int(row[2]),
            "symbol": str(row[3]),
            "score": _num(row[4]),
            "weight": _num(row[5]),
            "reason_codes": _json(row[6], []),
            "factor_contributions": _json(row[7], {}),
            "confirm_rules": _json(row[8], None),
            "entry_date": row[9],
            "entry_price": _num(row[10]),
            "entry_deferred_days": row[11],
            "hit_summary": _json(row[12], None),
        }
        for row in rows
    ]


def _strategy_list(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[int, dict[str, Any]] = {}
    for row in rows:
        seen.setdefault(
            row["strategy_id"],
            {
                "strategy_id": row["strategy_id"],
                "name": row["name"],
                "version": row["version"],
            },
        )
    return [seen[key] for key in sorted(seen)]


def _ranks_by_strategy(rows: list[dict[str, Any]]) -> dict[tuple[int, str], int]:
    groups: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(row["strategy_id"], []).append(row)
    ranks: dict[tuple[int, str], int] = {}
    for strategy_id, items in groups.items():
        for index, row in enumerate(items):
            row["_count"] = len(items)
            ranks[(strategy_id, row["symbol"])] = index + 1
    return ranks


def _stock_info(conn: Connection, symbols: list[str]) -> dict[str, dict[str, Any]]:
    if not symbols:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, name, board, list_date FROM stock WHERE symbol = ANY(%s)",
            (symbols,),
        )
        rows = cur.fetchall()
    return {
        str(row[0]): {
            "name": str(row[1]),
            "board": str(row[2] or ""),
            "list_date": _iso(row[3]),
        }
        for row in rows
    }


def _status_info(
    conn: Connection,
    symbols: list[str],
    trade_date: date,
) -> dict[str, dict[str, Any]]:
    if not symbols:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, tradestatus, is_st FROM stock_status "
            "WHERE trade_date = %s AND symbol = ANY(%s)",
            (trade_date, symbols),
        )
        rows = cur.fetchall()
    return {str(row[0]): {"tradestatus": row[1], "is_st": row[2]} for row in rows}


def _delisting_info(
    conn: Connection,
    symbols: list[str],
    trade_date: date,
) -> dict[str, dict[str, Any]]:
    if not symbols:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, delist_date, is_rehab FROM delisting_info "
            "WHERE symbol = ANY(%s) AND delist_date >= %s",
            (symbols, trade_date),
        )
        rows = cur.fetchall()
    return {str(row[0]): {"delist_date": _iso(row[1]), "is_rehab": bool(row[2])} for row in rows}


def _limit_pool(
    conn: Connection,
    symbols: list[str],
    trade_date: date,
) -> dict[str, list[dict[str, Any]]]:
    if not symbols:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, pool_type, consec_boards FROM limit_pool "
            "WHERE trade_date = %s AND symbol = ANY(%s) "
            "ORDER BY symbol, pool_type",
            (trade_date, symbols),
        )
        rows = cur.fetchall()
    pools: dict[str, list[dict[str, Any]]] = {}
    for symbol, pool_type, boards in rows:
        pools.setdefault(str(symbol), []).append(
            {"pool_type": str(pool_type), "consec_boards": int(boards or 1)}
        )
    return pools


def _top_traders(
    conn: Connection,
    symbols: list[str],
    trade_date: date,
) -> dict[str, dict[str, Any]]:
    if not symbols:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, reason, seat_name, net_amount
            FROM top_traders
            WHERE trade_date = %s AND symbol = ANY(%s)
            """,
            (trade_date, symbols),
        )
        rows = cur.fetchall()

    # 同一股票同日可能命中多张榜；选代表榜（优先单日，其次净额绝对值最大），
    # 只用该榜的汇总净额与席位，避免多张榜重复累加。
    boards: dict[tuple[str, str], dict[str, Any]] = {}
    for symbol, reason, seat_name, net in rows:
        reason_text = str(reason or "")
        board = boards.setdefault(
            (symbol, reason_text),
            {
                "symbol": symbol,
                "scope": reason_scope(reason_text),
                "summary_net": None,
                "seat_net": 0.0,
                "institution_net": 0.0,
                "seats": 0,
            },
        )
        net_f = _num(net) or 0.0
        if seat_name is None or str(seat_name).strip() == "":
            board["summary_net"] = net_f
            continue
        board["seat_net"] += net_f
        board["seats"] += 1
        if "机构专用" in str(seat_name):
            board["institution_net"] += net_f

    primary: dict[str, dict[str, Any]] = {}
    for (symbol, _reason), board in boards.items():
        net_amount = board["summary_net"] if board["summary_net"] is not None else board["seat_net"]
        board["net_amount"] = net_amount
        current = primary.get(symbol)
        if (
            current is None
            or (board["scope"] == "单日" and current["scope"] != "单日")
            or (board["scope"] == current["scope"] and abs(net_amount) > abs(current["net_amount"]))
        ):
            primary[symbol] = board

    return {
        symbol: {
            "net_amount": board["net_amount"],
            "institution_net": board["institution_net"],
            "seats": board["seats"],
        }
        for symbol, board in primary.items()
    }


def _corporate_events(
    conn: Connection,
    symbols: list[str],
    trade_date: date,
    window_days: int,
) -> dict[str, list[dict[str, Any]]]:
    if not symbols:
        return {}
    start = trade_date - timedelta(days=window_days)
    end = trade_date + timedelta(days=window_days)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, ex_date, event_type, cash_per_share, share_ratio,
                   alloc_price, alloc_ratio, announce_date, source
            FROM corporate_event
            WHERE symbol = ANY(%s) AND ex_date BETWEEN %s AND %s
              AND (announce_date IS NULL OR announce_date <= %s)
            ORDER BY symbol, ex_date
            """,
            (symbols, start, end, trade_date),
        )
        rows = cur.fetchall()
    events: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        events.setdefault(str(row[0]), []).append(
            {
                "ex_date": _iso(row[1]),
                "event_type": str(row[2]),
                "cash_per_share": _num(row[3]),
                "share_ratio": _num(row[4]),
                "alloc_price": _num(row[5]),
                "alloc_ratio": _num(row[6]),
                "announce_date": _iso(row[7]),
                "source": str(row[8] or ""),
            }
        )
    return events


def _factor_categories(
    conn: Connection,
    names: list[str],
) -> dict[str, str]:
    if not names:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name, category FROM factor_registry WHERE name = ANY(%s)",
            (names,),
        )
        rows = cur.fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


def _coverage_pending(conn: Connection, symbols: list[str]) -> set[str]:
    if not symbols:
        return set()
    try:
        audit = classify_coverage(conn, symbols)
    except Exception as exc:  # noqa: BLE001 - 台账缺失不应让整张仪表盘失败
        logger.warning("事件覆盖分桶失败：{}", exc)
        return set()
    return set(audit.pending)


def _conflicts_by_symbol(
    conn: Connection,
    symbols: list[str],
) -> dict[str, list[EventConflict]]:
    if not symbols:
        return {}
    try:
        conflicts = list_conflicts(conn, symbols=symbols)
    except Exception as exc:  # noqa: BLE001 - 台账缺失不应让整张仪表盘失败
        logger.warning("事件分歧读取失败：{}", exc)
        return {}
    grouped: dict[str, list[EventConflict]] = {}
    for item in conflicts:
        grouped.setdefault(item.symbol, []).append(item)
    return grouped


def _news_by_symbol(
    conn: Connection,
    symbols: list[str],
    trade_date: date,
    rules: DecisionSettings,
) -> dict[str | None, list[dict[str, Any]]]:
    """PIT 新闻：只取 `published_at <= 当日结束` 的行；`None` 键是市场级新闻。"""
    if not symbols:
        return {}
    _, until = day_window(trade_date)
    since = until - timedelta(days=max(1, rules.news_window_days))
    return load_news_by_symbols(
        conn, symbols, since=since, until=until, per_symbol=rules.news_limit
    )


def _read_bars(root: Path, symbol: str, trade_date: date) -> pd.DataFrame | None:
    """只读决策需要的两年分区：60 日均线/20 日低点跨不过两个自然年。"""
    try:
        frames = []
        for year in (trade_date.year - 1, trade_date.year):
            path = root / "daily" / f"year={year}" / f"symbol={symbol}.parquet"
            if path.exists():
                frames.append(pd.read_parquet(path, columns=["date", "low", "close"]))
    except Exception as exc:  # noqa: BLE001 - 单票读失败按缺数据处理
        logger.warning("日线 {} 读取失败：{}", symbol, exc)
        return None
    if not frames:
        return None
    bars = pd.concat(frames, ignore_index=True)
    days = pd.to_datetime(bars["date"], errors="coerce").dt.date
    window = bars.loc[days <= trade_date]
    if window.empty:
        return None
    return window.sort_values("date").reset_index(drop=True)


def _contribution_factors(rows: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for row in rows:
        for name in row.get("factor_contributions") or {}:
            names.append(str(name))
    return list(dict.fromkeys(names))


def _factor_percentiles(
    root: Path,
    trade_date: date,
    rows: list[dict[str, Any]],
    symbols: list[str],
) -> dict[str, dict[str, float]]:
    names = _contribution_factors(rows)
    if not names or not symbols:
        return {}
    by_factor: dict[str, dict[str, float]] = {}
    for name in names:
        try:
            frame = load_factor_values(root, name, start=trade_date, end=trade_date)
        except Exception as exc:  # noqa: BLE001 - 缺因子值就写 missing，不编造分位
            logger.warning("因子 {} 读取失败：{}", name, exc)
            continue
        if frame.empty:
            continue
        # 落盘分区读回来是 DatetimeIndex；直接拿 date 做成员判断会永远 False（静默丢分位）
        frame.index = pd.Index(pd.DatetimeIndex(frame.index).to_series().dt.date)
        if trade_date not in frame.index:
            continue
        series = frame.loc[trade_date].dropna()
        if series.empty:
            continue
        ranks = series.rank(pct=True)
        for symbol in symbols:
            if symbol in ranks.index:
                by_factor.setdefault(symbol, {})[name] = round(float(ranks[symbol]) * 100.0, 2)
    return by_factor


def _data_quality(
    conn: Connection,
    root: Path,
    trade_date: date,
    symbols: list[str],
) -> tuple[list[dict[str, Any]], bool, bool, bool]:
    gates: list[dict[str, Any]] = []

    event_checks = []
    try:
        event_checks = run_event_gate(conn, root, trade_date, universe=symbols or None)
    except Exception as exc:  # noqa: BLE001 - 门禁自身失败按 fail 报出
        logger.warning("事件门禁执行失败：{}", exc)
        gates.append(
            {
                "name": "event_freshness",
                "status": "fail",
                "detail": {"ok": False, "detail": f"{type(exc).__name__}: {exc}"},
            }
        )
        event_failed = True
        event_global = True
    else:
        failed_names = {item.name for item in event_checks if not item.ok}
        event_ok = not failed_names
        gates.append(
            {
                "name": "event_freshness",
                "status": "pass" if event_ok else "fail",
                "detail": {
                    "ok": event_ok,
                    "failed": sorted(failed_names),
                    "checks": [item.to_dict() for item in event_checks],
                },
            }
        )
        event_failed = not event_ok
        # 台账整体滞后（events_lag）不分标的：所有卡的事件证据都站在同一份旧账上
        event_global = "events_lag" in failed_names

    active_factors = _active_factor_names(conn)
    factor_check = check_factors(root, trade_date, active_factors)
    factor_failed = not factor_check.ok
    gates.append(
        {
            "name": "factors",
            "status": "pass" if factor_check.ok else "warn",
            "detail": factor_check.to_dict(),
        }
    )

    signal_check = check_signals(conn, trade_date, _active_strategy_ids(conn))
    gates.append(
        {
            "name": "signals",
            "status": "pass" if signal_check.ok else "warn",
            "detail": signal_check.to_dict(),
        }
    )
    return gates, event_failed, event_global, factor_failed


def _active_factor_names(conn: Connection) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM factor_registry WHERE status = 'active' ORDER BY name")
        return [str(row[0]) for row in cur.fetchall()]


def _active_strategy_ids(conn: Connection) -> list[int]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT strategy_id FROM (
              SELECT DISTINCT ON (name) strategy_id, name, version
              FROM strategy_config WHERE status = 'active'
              ORDER BY name, version DESC
            ) latest ORDER BY strategy_id
            """
        )
        return [int(row[0]) for row in cur.fetchall()]


def _market_section(
    conn: Connection,
    root: Path,
    trade_date: date,
) -> dict[str, Any]:
    """市场氛围；任一子项失败只置空并留 warning，不影响卡片。"""
    section: dict[str, Any] = {"overview": None, "limit_up": None, "top_traders": None}
    try:
        section["overview"] = market_overview(conn, trade_date, root)
    except Exception as exc:  # noqa: BLE001
        logger.warning("市场概览生成失败：{}", exc)
    try:
        section["limit_up"] = limit_up_review(conn, trade_date)
    except Exception as exc:  # noqa: BLE001
        logger.warning("涨停复盘生成失败：{}", exc)
    try:
        section["top_traders"] = top_traders_review(conn, trade_date)
    except Exception as exc:  # noqa: BLE001
        logger.warning("龙虎榜复盘生成失败：{}", exc)
    return section


# ---- 小工具 ----


def _risk(code: str, text: str, severity: str, refs: list[str]) -> dict[str, Any]:
    return {"code": code, "text": text, "severity": severity, "source_refs": refs}


def _catalyst(code: str, text: str, refs: list[str]) -> dict[str, Any]:
    return {"code": code, "text": text, "source_refs": refs}


def _event_text(item: dict[str, Any]) -> str:
    parts = [str(item["event_type"]), f"除权日 {item['ex_date']}"]
    if item.get("cash_per_share"):
        parts.append(f"每股现金 {item['cash_per_share']:.4f}")
    if item.get("share_ratio"):
        parts.append(f"每股送转 {item['share_ratio']:.4f}")
    if item.get("alloc_ratio"):
        parts.append(f"配股比例 {item['alloc_ratio']:.4f}")
    if item.get("source"):
        parts.append(f"源 {item['source']}")
    return "，".join(parts)


def _event_evidence(item: dict[str, Any]) -> dict[str, Any]:
    return dict(item)


def _news_evidence(items: list[dict[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    """跨源同一条只留一行（dedupe_hash 在入库时已唯一，这里兜住市场级+个股重复传入）。"""
    unique: dict[str, dict[str, Any]] = {}
    for item in items:
        unique.setdefault(str(item["dedupe_hash"]), item)
    ordered = sorted(
        unique.values(),
        key=lambda item: (str(item.get("published_at") or ""), int(item.get("news_id") or 0)),
        reverse=True,
    )
    return [
        {
            "news_id": int(item["news_id"]),
            "ref": f"news_item:{item['dedupe_hash']}",
            "kind": item.get("kind"),
            "provider": item.get("provider"),
            "source": item.get("source"),
            "title": item.get("title"),
            "url": item.get("url"),
            "published_at": item.get("published_at"),
        }
        for item in ordered[: max(1, int(limit))]
    ]


def _json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _as_payload(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        return json.loads(value)
    return {}


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if pd.notna(number) else None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _money(value: Any) -> str:
    number = _num(value)
    if number is None:
        return "-"
    if abs(number) >= 1e8:
        return f"{number / 1e8:.2f} 亿"
    if abs(number) >= 1e4:
        return f"{number / 1e4:.2f} 万"
    return f"{number:.2f}"


def _fmt(value: Any) -> str:
    number = _num(value)
    return "-" if number is None else f"{number:.2f}"


__all__ = [
    "CONCLUSIONS",
    "CONCLUSION_AVOID",
    "CONCLUSION_FOCUS",
    "CONCLUSION_WATCH",
    "DecisionSettings",
    "build_decision",
    "decision_content_hash",
    "decision_history",
    "load_decision",
    "save_decision",
    "summarize_decision",
]
