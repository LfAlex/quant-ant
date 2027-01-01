"""次日确认规则层（票 36）。

条件只描述"确认/放弃"，不产生下单指令：
- 历史候选（strategy_signal）→ 次日跳空/量比/收益统计；
- 网格搜索跳空区间与量比下限，条件参数全部来自历史统计并附样本量 n；
- T 日收盘后为短线榜单生成确认条件，T+1 收盘后回填是否兑现及收益。
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import product
from typing import Any, cast

import numpy as np
import pandas as pd
from psycopg.connection import Connection

from quant.core.jsonutil import jsonable
from quant.core.numeric import numeric_series
from quant.strategy.config import ConfirmRules, StrategyConfig
from quant.strategy.engine import Signal

CONDITION_VERSION = 1
HIT_DEFINITION = "next_return > 0"
_HISTORY_COLUMNS = (
    "trade_date",
    "next_date",
    "symbol",
    "prev_close",
    "prev_amount",
    "next_open",
    "next_close",
    "next_amount",
    "open_gap",
    "money_rate",
    "next_return",
    "intraday_hold",
)


class InsufficientHistoryError(ValueError):
    """历史候选样本不足，无法生成确认条件。"""


@dataclass(frozen=True)
class ConditionSet:
    """由历史统计生成的一组确认阈值。"""

    open_gap_range: tuple[float, float]
    money_rate_min: float
    intraday_confirm: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "open_gap_range": [float(self.open_gap_range[0]), float(self.open_gap_range[1])],
            "money_rate_min": float(self.money_rate_min),
            "intraday_confirm": bool(self.intraday_confirm),
            "definition": "开盘跳空落在区间且次日量比不低于下限，可选收盘不破前收",
            "version": CONDITION_VERSION,
        }


def derive_conditions(
    history: pd.DataFrame,
    rules: ConfirmRules,
) -> tuple[ConditionSet, dict[str, Any]]:
    """从历史候选的次日结果中搜索最优确认阈值。

    history 需含 open_gap / money_rate / next_return / intraday_hold。
    返回条件与统计（sample_n、hit_rate、base_hit_rate、lift 等）。
    """
    frame = _clean_history(history)
    if len(frame) < rules.min_history_samples:
        raise InsufficientHistoryError(
            f"历史候选样本 {len(frame)} 条，少于最小样本 {rules.min_history_samples}"
        )

    gap = numeric_series(frame["open_gap"])
    money = numeric_series(frame["money_rate"])
    returns = numeric_series(frame["next_return"])
    hold = frame["intraday_hold"].fillna(False).astype(bool)

    gap_low, gap_high = rules.open_gap_bounds
    money_low, money_high = rules.money_rate_bounds
    lows = _bounded_quantiles(gap, (0.0, 0.1, 0.2), gap_low, gap_high)
    highs = _bounded_quantiles(gap, (0.8, 0.9, 1.0), gap_low, gap_high)
    money_cuts = _bounded_quantiles(money, (0.0, 0.25, 0.5), money_low, money_high)

    base_hit = float((returns > 0).mean())
    best: tuple[tuple[float, int, float], ConditionSet, pd.Series] | None = None

    for low, high, cut in product(lows, highs, money_cuts):
        if low >= high:
            continue
        mask = gap.between(low, high) & (money >= cut) & hold
        n_pass = int(mask.sum())
        if n_pass < rules.min_history_samples:
            continue
        hit_rate = float((returns[mask] > 0).mean())
        key = (hit_rate, n_pass, -(high - low))
        if best is None or key > best[0]:
            best = (key, ConditionSet((low, high), cut, rules.intraday_confirm), mask)

    if best is None:
        # 样本足够但网格组合不足：退回全区间，保留统计中的实际样本量。
        condition = ConditionSet((gap_low, gap_high), money_low, rules.intraday_confirm)
        mask = gap.between(*condition.open_gap_range) & (money >= condition.money_rate_min)
        mask = mask & hold if condition.intraday_confirm else mask
        meets_min = int(mask.sum()) >= rules.min_history_samples
    else:
        _, condition, mask = best
        meets_min = True

    selected = cast(pd.Series, returns.loc[mask])
    sample_n = int(mask.sum())
    hit_rate = float((selected > 0).mean()) if sample_n else float("nan")
    stats: dict[str, Any] = {
        "condition_version": CONDITION_VERSION,
        "as_of": _history_as_of(frame),
        "history_n": int(len(frame)),
        "sample_n": sample_n,
        "base_hit_rate": round(base_hit, 6),
        "hit_rate": round(hit_rate, 6) if sample_n else None,
        "lift": round(hit_rate - base_hit, 6) if sample_n else None,
        "mean_return": round(float(selected.mean()), 6) if sample_n else None,
        "median_return": round(float(selected.median()), 6) if sample_n else None,
        "meets_floor": bool(sample_n and hit_rate >= rules.hit_rate_floor),
        "meets_min_samples": meets_min,
        "hit_rate_floor": float(rules.hit_rate_floor),
        "lookback_days": int(rules.lookback_days),
        "hit_definition": HIT_DEFINITION,
    }
    return condition, stats


def condition_mask(frame: pd.DataFrame, conditions: Mapping[str, Any]) -> pd.Series:
    """按已存条件计算通过掩码；缺字段按未通过处理。"""
    low, high = (float(value) for value in conditions["open_gap_range"])
    gap = numeric_series(frame["open_gap"])
    money = numeric_series(frame["money_rate"])
    mask = gap.between(low, high) & (money >= float(conditions["money_rate_min"]))
    if bool(conditions.get("intraday_confirm", True)):
        mask &= frame["intraday_hold"].fillna(False).astype(bool)
    return mask.fillna(False).astype(bool)


def evaluate_conditions(
    outcome: Mapping[str, Any],
    conditions: Mapping[str, Any],
) -> dict[str, Any]:
    """单条已实现结果 → 是否确认、是否命中。"""
    gap = float(outcome["open_gap"])
    money = float(outcome["money_rate"])
    low, high = (float(value) for value in conditions["open_gap_range"])
    checks = {
        "open_gap": bool(low <= gap <= high),
        "money_rate": bool(money >= float(conditions["money_rate_min"])),
        "intraday_confirm": bool(
            not conditions.get("intraday_confirm", True)
            or bool(outcome.get("intraday_hold", False))
        ),
    }
    passed = all(checks.values())
    next_return = float(outcome["next_return"])
    realized = {
        "next_date": _iso_date(outcome.get("next_date")),
        "prev_close": _round(outcome.get("prev_close")),
        "next_open": _round(outcome.get("next_open")),
        "next_close": _round(outcome.get("next_close")),
        "open_gap": _round(gap),
        "money_rate": _round(money),
        "next_return": _round(next_return),
        "intraday_hold": bool(outcome.get("intraday_hold", False)),
        "checks": checks,
        "passed": passed,
        "hit": bool(next_return > 0),
        "conditional_hit": bool(passed and next_return > 0),
        "hit_definition": HIT_DEFINITION,
    }
    return realized


def next_day_outcomes(
    signals: pd.DataFrame,
    prices: pd.DataFrame,
) -> pd.DataFrame:
    """候选信号 × 日线 → 次日跳空/量比/收益。

    prices 需含 date/symbol/hfq_open/hfq_close/amount；以信号日收盘为基准，
    取该股票下一个有行情的交易日计算实现值。
    """
    if signals is None or signals.empty or prices is None or prices.empty:
        return pd.DataFrame(columns=pd.Index(_HISTORY_COLUMNS))

    required = {"date", "symbol", "hfq_open", "hfq_close", "amount"}
    missing = required - set(prices.columns)
    if missing:
        raise ValueError(f"行情缺少列 {sorted(missing)}")

    signal_frame = signals.copy()
    signal_frame["trade_date"] = [_as_date(value) for value in signal_frame["trade_date"]]
    signal_frame["symbol"] = signal_frame["symbol"].astype(str)
    by_symbol = {symbol: group for symbol, group in signal_frame.groupby("symbol", sort=False)}

    price_frame = prices[["date", "symbol", "hfq_open", "hfq_close", "amount"]].copy()
    price_frame["date"] = [_as_date(value) for value in price_frame["date"]]
    price_frame["symbol"] = price_frame["symbol"].astype(str)

    rows: list[dict[str, Any]] = []
    for symbol, group in price_frame.groupby("symbol", sort=False):
        candidates = by_symbol.get(symbol)
        if candidates is None:
            continue
        group = cast(pd.DataFrame, group).sort_values("date")
        dates = list(group["date"])
        opens = numeric_series(group["hfq_open"]).to_numpy(dtype=float)
        closes = numeric_series(group["hfq_close"]).to_numpy(dtype=float)
        amounts = numeric_series(group["amount"]).to_numpy(dtype=float)
        for signal_date in candidates["trade_date"]:
            pos = bisect_right(dates, signal_date) - 1
            if pos < 0 or dates[pos] != signal_date or pos + 1 >= len(dates):
                continue
            prev_close = closes[pos]
            prev_amount = amounts[pos]
            next_open = opens[pos + 1]
            next_close = closes[pos + 1]
            next_amount = amounts[pos + 1]
            if not _positive(prev_close) or not _positive(next_open) or not _positive(next_close):
                continue
            money_rate = (
                float(next_amount / prev_amount)
                if _positive(prev_amount) and np.isfinite(next_amount)
                else float("nan")
            )
            rows.append(
                {
                    "trade_date": signal_date,
                    "next_date": dates[pos + 1],
                    "symbol": symbol,
                    "prev_close": float(prev_close),
                    "prev_amount": float(prev_amount),
                    "next_open": float(next_open),
                    "next_close": float(next_close),
                    "next_amount": float(next_amount),
                    "open_gap": float(next_open / prev_close - 1.0),
                    "money_rate": money_rate,
                    "next_return": float(next_close / prev_close - 1.0),
                    "intraday_hold": bool(next_close >= prev_close),
                }
            )
    return pd.DataFrame(rows, columns=pd.Index(_HISTORY_COLUMNS))


def generate_confirm_rows(
    strategy_id: int,
    trade_date: date,
    signals: Sequence[Signal],
    condition: ConditionSet,
    stats: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """为当日榜单生成次日确认行（只描述条件，不下单）。"""
    conditions = condition.to_dict()
    stats_payload = dict(stats)
    rows: list[dict[str, Any]] = []
    for signal in signals:
        rows.append(
            {
                "trade_date": trade_date,
                "strategy_id": strategy_id,
                "symbol": signal.symbol,
                "candidate_reason": list(signal.reason_codes),
                "conditions": conditions,
                "stats": stats_payload,
            }
        )
    return rows


def save_confirm_rows(
    conn: Connection,
    rows: Sequence[Mapping[str, Any]],
) -> int:
    """写入确认条件；同主键幂等覆盖，不清空已回填的 realized。"""
    if not rows:
        return 0
    with conn.cursor() as cur:
        for row in rows:
            cur.execute(
                """
                INSERT INTO next_day_confirm
                  (trade_date, strategy_id, symbol, candidate_reason,
                   conditions, stats, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (trade_date, strategy_id, symbol) DO UPDATE SET
                  candidate_reason = EXCLUDED.candidate_reason,
                  conditions = EXCLUDED.conditions,
                  stats = EXCLUDED.stats,
                  updated_at = now()
                """,
                (
                    row["trade_date"],
                    row["strategy_id"],
                    row["symbol"],
                    _json_text(row["candidate_reason"]),
                    _json_text(row["conditions"]),
                    _json_text(row["stats"]),
                ),
            )
    return len(rows)


def process_confirm_day(
    conn: Connection,
    *,
    trade_date: date,
    strategies: Sequence[tuple[int, str, StrategyConfig]],
    signals_by_strategy: Mapping[int, Sequence[Signal]],
    prices: pd.DataFrame,
) -> dict[str, Any]:
    """回填已到期确认 + 为当日信号生成新的确认条件。"""
    generated: dict[str, int] = {}
    backfilled: dict[str, int] = {}
    stats_by_strategy: dict[str, dict[str, Any]] = {}
    skipped: dict[str, str] = {}
    failures: dict[str, str] = {}

    for strategy_id, name, config in strategies:
        rules = config.confirm
        if rules is None:
            continue
        start = trade_date - timedelta(days=max(rules.lookback_days * 2, 30))
        signals = _load_signal_history(conn, strategy_id, start, trade_date)
        outcomes = next_day_outcomes(signals, prices)
        outcome_by_key = {
            (row["trade_date"], row["symbol"]): row for row in outcomes.to_dict(orient="records")
        }

        backfilled[name] = _backfill_pending(conn, strategy_id, start, trade_date, outcome_by_key)

        realized = (
            cast(
                pd.DataFrame,
                outcomes.loc[outcomes["next_date"].map(lambda value: value <= trade_date), :],
            )
            if not outcomes.empty
            else outcomes
        )
        try:
            condition, stats = derive_conditions(realized, rules)
        except InsufficientHistoryError as exc:
            skipped[name] = str(exc)
            continue

        rows = generate_confirm_rows(
            strategy_id,
            trade_date,
            signals_by_strategy.get(strategy_id, []),
            condition,
            stats,
        )
        save_confirm_rows(conn, rows)
        generated[name] = len(rows)
        stats_by_strategy[name] = stats

    detail: dict[str, Any] = {
        "generated": generated,
        "backfilled": backfilled,
        "stats": stats_by_strategy,
        "skipped": skipped,
        "failures": failures,
    }
    if failures:
        detail["warn"] = True
    return detail


def summarize_confirm_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """汇总确认表的回填表现与历史条件胜率（API 使用）。"""
    items = list(rows)
    realized = [item["realized"] for item in items if item.get("realized")]
    passed = [entry for entry in realized if entry.get("passed")]
    hits = [entry for entry in passed if entry.get("conditional_hit")]
    per_strategy: dict[int, dict[str, Any]] = {}
    for item in items:
        stats = item.get("stats") or {}
        bucket = per_strategy.setdefault(
            int(item["strategy_id"]),
            {
                "strategy_id": int(item["strategy_id"]),
                "strategy_name": item.get("strategy_name"),
                "candidates": 0,
                "sample_n": int(stats.get("sample_n") or 0),
                "historical_hit_rate": stats.get("hit_rate"),
            },
        )
        bucket["candidates"] += 1
    return {
        "candidates": len(items),
        "strategies": len(per_strategy),
        "backfilled": len(realized),
        "passed": len(passed),
        "hits": len(hits),
        "condition_hit_rate": (len(hits) / len(passed)) if passed else None,
        "by_strategy": [per_strategy[key] for key in sorted(per_strategy)],
    }


def load_confirm_rows(
    conn: Connection,
    trade_date: date,
    strategy_id: int | None = None,
) -> list[dict[str, Any]]:
    """读取某交易日确认表（含策略名与回填结果）。"""
    sql = """
        SELECT n.trade_date, n.strategy_id, s.name, n.symbol,
               n.candidate_reason, n.conditions, n.stats, n.realized
        FROM next_day_confirm n
        JOIN strategy_config s ON s.strategy_id = n.strategy_id
        WHERE n.trade_date = %s
    """
    params: list[Any] = [trade_date]
    if strategy_id is not None:
        sql += " AND n.strategy_id = %s"
        params.append(strategy_id)
    sql += " ORDER BY n.strategy_id, n.symbol"
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return [
        {
            "trade_date": _iso_date(row[0]),
            "strategy_id": int(row[1]),
            "strategy_name": row[2],
            "symbol": str(row[3]),
            "candidate_reason": _as_json(row[4]) or [],
            "conditions": _as_json(row[5]) or {},
            "stats": _as_json(row[6]) or {},
            "realized": _as_json(row[7]),
        }
        for row in rows
    ]


def confirm_payload(
    conn: Connection,
    trade_date: date,
    strategy_id: int | None = None,
) -> dict[str, Any]:
    """API 响应体：条件表 + 回填结果 + 历史条件胜率。"""
    rows = load_confirm_rows(conn, trade_date, strategy_id)
    return jsonable(
        {
            "trade_date": trade_date.isoformat(),
            "strategy_id": strategy_id,
            "items": rows,
            "summary": summarize_confirm_rows(rows),
        }
    )


# ---- 内部 ----


def _load_signal_history(
    conn: Connection,
    strategy_id: int,
    start: date,
    end: date,
) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, symbol
            FROM strategy_signal
            WHERE strategy_id = %s AND trade_date BETWEEN %s AND %s
            ORDER BY trade_date, symbol
            """,
            (strategy_id, start, end),
        )
        rows = cur.fetchall()
    if not rows:
        return pd.DataFrame(columns=pd.Index(["trade_date", "symbol"]))
    frame = pd.DataFrame(rows, columns=pd.Index(["trade_date", "symbol"]))
    frame["symbol"] = frame["symbol"].astype(str)
    return frame


def _backfill_pending(
    conn: Connection,
    strategy_id: int,
    start: date,
    trade_date: date,
    outcome_by_key: Mapping[tuple[date, str], Mapping[str, Any]],
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, symbol, conditions
            FROM next_day_confirm
            WHERE strategy_id = %s
              AND realized IS NULL
              AND trade_date BETWEEN %s AND %s
            """,
            (strategy_id, start, trade_date),
        )
        pending = cur.fetchall()

        updated = 0
        for signal_date, symbol, stored in pending:
            outcome = outcome_by_key.get((signal_date, str(symbol)))
            if outcome is None or outcome["next_date"] > trade_date:
                continue
            conditions = _as_json(stored) or {}
            if not conditions:
                continue
            realized = evaluate_conditions(outcome, conditions)
            cur.execute(
                """
                UPDATE next_day_confirm
                SET realized = %s, updated_at = now()
                WHERE trade_date = %s AND strategy_id = %s AND symbol = %s
                """,
                (_json_text(realized), signal_date, strategy_id, symbol),
            )
            updated += cur.rowcount
    return int(updated)


def _clean_history(history: pd.DataFrame) -> pd.DataFrame:
    if history is None or history.empty:
        return pd.DataFrame(columns=pd.Index(list(_HISTORY_COLUMNS)))
    frame = history.copy()
    for column in ("open_gap", "money_rate", "next_return"):
        if column not in frame.columns:
            return pd.DataFrame(columns=pd.Index(list(_HISTORY_COLUMNS)))
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if "intraday_hold" not in frame.columns:
        frame["intraday_hold"] = True
    if "next_date" not in frame.columns:
        frame["next_date"] = frame.get("trade_date")
    return frame.dropna(subset=["open_gap", "money_rate", "next_return"])


def _bounded_quantiles(
    series: pd.Series,
    quantiles: Sequence[float],
    low: float,
    high: float,
) -> list[float]:
    values = {round(float(min(max(series.quantile(q), low), high)), 6) for q in quantiles}
    return sorted(values)


def _history_as_of(frame: pd.DataFrame) -> str | None:
    if "next_date" in frame.columns and not bool(frame["next_date"].isna().all()):
        return _iso_date(frame["next_date"].max())
    if "trade_date" in frame.columns and not bool(frame["trade_date"].isna().all()):
        return _iso_date(frame["trade_date"].max())
    return None


def _positive(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return np.isfinite(number) and number > 0


def _round(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    if not np.isfinite(number):
        return None
    return round(number, 6)


def _as_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, pd.Timestamp):
        return value
    if isinstance(value, pd.Timestamp):
        return value.date()
    return date.fromisoformat(str(value)[:10])


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    return _as_date(value).isoformat()


def _as_json(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    return json.loads(value)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)
