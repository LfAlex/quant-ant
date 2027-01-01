"""模拟组合（P0）：跟随启用策略的每日信号，按次日开盘回放最近 N 个交易日。

口径与边界：
- 信号来源是 `strategy_signal`（用户当天实际看到的榜单与权重），不重算因子；
- 成交在信号日后的下一个交易日开盘，含佣金（最低 5 元）、卖出印花税与滑点；
- 每日收盘市值重估，净值以初始资金为基准；回放是研究口径，不是实盘成交；
- 每次重算整段窗口并整体替换，保证重复执行幂等。
"""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast

import pandas as pd
from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.backtest.market_rules import RuleSetMissing, resolve_rule
from quant.core.db import require_row
from quant.core.logger import logger
from quant.core.numeric import numeric_series
from quant.data.industry import get_industry_at
from quant.strategy.config import ExitRules

DEFAULT_WINDOW_DAYS = 90
MIN_COMMISSION = 5.0
LOT_SIZE = 100

BarLoader = Callable[[Sequence[str], date, date], pd.DataFrame]
BenchmarkLoader = Callable[[str], pd.Series | None]


@dataclass(frozen=True)
class PaperTarget:
    symbol: str
    weight: float | None = None
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PaperSettings:
    initial_cash: float = 1_000_000.0
    fee: float = 0.0003
    stamp: float = 0.0005
    slippage: float = 0.001
    lot_size: int = LOT_SIZE
    risk_free_rate: float = 0.03

    def __post_init__(self) -> None:
        if self.initial_cash <= 0:
            raise ValueError("initial_cash 必须为正")
        for name in ("fee", "stamp", "slippage"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} 不能为负")
        if self.lot_size <= 0:
            raise ValueError("lot_size 必须为正")


def paper_cost_model(settings: PaperSettings) -> dict[str, Any]:
    terms = {
        "method": "paper-open-v1",
        "commission": settings.fee,
        "minimum_commission": MIN_COMMISSION,
        "stamp": settings.stamp,
        "slippage": settings.slippage,
        "lot_size": settings.lot_size,
    }
    version = hashlib.sha256(json.dumps(terms, sort_keys=True).encode()).hexdigest()
    return {"version": version, **terms}


@dataclass
class PaperResult:
    nav: list[dict[str, Any]] = field(default_factory=list)
    positions: list[dict[str, Any]] = field(default_factory=list)
    trades: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def nav_days(self) -> int:
        return len(self.nav)


def _normalized_targets(targets: Sequence[PaperTarget]) -> dict[str, float]:
    positive = [(item.symbol, float(item.weight or 0.0)) for item in targets]
    total = sum(weight for _, weight in positive if weight > 0)
    if total <= 0:
        even = 1.0 / len(positive) if positive else 0.0
        return {symbol: even for symbol, _ in positive}
    # 缺失权重按等权补，不让空值把该票静默剔除。
    missing = [symbol for symbol, weight in positive if weight <= 0]
    if missing:
        fill = min(1.0 / len(positive), total / max(1, len(positive) - len(missing)))
        result = {symbol: (weight if weight > 0 else fill) for symbol, weight in positive}
        scale = sum(result.values())
        return {symbol: weight / scale for symbol, weight in result.items()} if scale else {}
    return {symbol: weight / total for symbol, weight in positive}


def _commission(amount: float, rate: float) -> float:
    return max(amount * rate, MIN_COMMISSION)


def _signal_reason_text(codes: Sequence[str] | None) -> str | None:
    labels = [str(code).strip() for code in codes or () if str(code).strip()]
    return " / ".join(labels) or None


def _session_date(value: Any) -> date:
    if pd.isna(value):
        raise ValueError("交易日期缺失")
    return cast(pd.Timestamp, pd.Timestamp(value)).date()


def simulate_paper(
    signals: Mapping[date, Sequence[PaperTarget]],
    bars: pd.DataFrame,
    settings: PaperSettings,
    *,
    benchmark: pd.Series | None = None,
    calendar: Sequence[date] | None = None,
    exit_rules: ExitRules | None = None,
    top_n: int | None = None,
) -> PaperResult:
    """按日线回放一组信号，返回净值、持仓与成交。

    传入 exit_rules 时切换为「持有型」：已持有不因掉出榜单卖出，只由止损/
    止盈/最长持有触发；新信号只在空余仓位内买入，退出后按冷却期限制回补。
    """
    if not bars.empty and "trade_date" not in bars.columns and "date" in bars.columns:
        bars = bars.rename(columns={"date": "trade_date"})
    required = {"trade_date", "symbol", "open", "close"}
    if not bars.empty:
        missing = required - set(bars.columns)
        if missing:
            raise ValueError(f"行情缺少列 {sorted(missing)}")
    opens: dict[tuple[date, str], float] = {}
    closes: dict[tuple[date, str], float] = {}
    highs: dict[tuple[date, str], float] = {}
    lows: dict[tuple[date, str], float] = {}
    columns = ["trade_date", "symbol", "open", "close", "high", "low"]
    rows = bars.reindex(columns=columns, fill_value=0.0).itertuples(index=False, name=None)
    for raw_day, code, opening, closing, raw_high, raw_low in rows:
        day = _session_date(raw_day)
        symbol = str(code)
        open_price = float(opening or 0.0)
        close_price = float(closing or 0.0)
        high = float(raw_high or 0.0)
        low = float(raw_low or 0.0)
        if open_price > 0:
            opens[(day, symbol)] = open_price
        if close_price > 0:
            closes[(day, symbol)] = close_price
        if high > 0:
            highs[(day, symbol)] = high
        if low > 0:
            lows[(day, symbol)] = low

    days = list(calendar) if calendar is not None else sorted({day for day, _ in closes})
    if not days:
        return PaperResult(metrics=_empty_metrics(settings.initial_cash))

    exec_map: dict[date, list[tuple[date, Sequence[PaperTarget]]]] = {}
    for signal_date in sorted(signals):
        index = bisect_right(days, signal_date)
        if index < len(days):
            exec_map.setdefault(days[index], []).append((signal_date, signals[signal_date]))

    cash = float(settings.initial_cash)
    # symbol -> [qty, 成本总额]；成本只按成交价累计（不含费用），与回测账户口径一致。
    holdings: dict[str, list[float]] = {}
    entry_meta: dict[str, dict[str, Any]] = {}
    cooldown_until: dict[str, int] = {}
    last_close: dict[str, float] = {}
    nav_rows: list[dict[str, Any]] = []
    trades: list[dict[str, Any]] = []
    peak = float(settings.initial_cash)

    def price_at(day: date, symbol: str) -> float | None:
        return opens.get((day, symbol)) or last_close.get(symbol)

    def structural_stop(day_index: int, symbol: str, entry_price: float) -> float | None:
        """前侧阳线止损：买入前最近一根阳线的最低价，找不到/高于买价则返回 None。"""
        if exit_rules is None or exit_rules.stop_loss_mode != "candle_low":
            return None
        for offset in range(1, int(exit_rules.stop_lookback) + 1):
            index = day_index - offset
            if index < 0:
                break
            prev_day = days[index]
            open_price = opens.get((prev_day, symbol))
            close = closes.get((prev_day, symbol))
            if open_price is None or close is None:
                continue
            if close <= open_price:
                continue
            low = lows.get((prev_day, symbol), min(open_price, close))
            return low if low < entry_price else None
        return None

    def sell_all(day: date, day_index: int, symbol: str, price: float, reason: str) -> None:
        nonlocal cash
        qty = int(holdings[symbol][0])
        cost = holdings[symbol][1] / qty if qty else 0.0
        amount = qty * price
        fee = _commission(amount, settings.fee) + amount * settings.stamp
        cash += amount - fee
        meta = entry_meta.get(symbol) or {}
        trades.append(
            {
                "signal_date": day,
                "trade_date": day,
                "symbol": symbol,
                "side": "sell",
                "quantity": qty,
                "price": price,
                "fee": fee,
                "amount": amount,
                "reason": reason,
                "cost": round(cost, 4),
                "pnl": round((price - cost) * qty - fee, 2),
                "holding_days": (day_index - int(meta["index"]) if "index" in meta else None),
            }
        )
        holdings.pop(symbol, None)
        entry_meta.pop(symbol, None)
        if exit_rules is not None:
            cooldown_until[symbol] = day_index + int(exit_rules.cooldown_days or 0)

    def run_exit_rules(day: date, day_index: int) -> None:
        if exit_rules is None:
            return
        stop_ratio = exit_rules.stop_loss
        for symbol in list(holdings):
            qty = int(holdings[symbol][0])
            meta = entry_meta.get(symbol)
            if qty <= 0 or meta is None:
                continue
            if day_index <= int(meta["index"]):
                continue  # T+1：买入当日不可卖
            open_price = opens.get((day, symbol))
            close = closes.get((day, symbol))
            if open_price is None and close is None:
                continue  # 停牌
            high = highs.get((day, symbol))
            low = lows.get((day, symbol))
            if high is None:
                high = max(value for value in (open_price, close) if value is not None)
            if low is None:
                low = min(value for value in (open_price, close) if value is not None)

            cost = holdings[symbol][1] / qty
            reason: str | None = None
            fill: float | None = None
            if (
                exit_rules.max_holding_days is not None
                and day_index - int(meta["index"]) >= exit_rules.max_holding_days
            ):
                reason = "max_holding"
                fill = open_price or close
            stop_price = meta.get("stop")
            if stop_price is None and stop_ratio is not None:
                stop_price = round(cost * (1 - stop_ratio), 2)
            if reason is None and stop_price is not None and low <= stop_price:
                reason = "stop_loss"
                fill = min(open_price, stop_price) if open_price is not None else stop_price
            if reason is None and stop_price is not None and exit_rules.take_profit_r is not None:
                target = round(cost + exit_rules.take_profit_r * (cost - stop_price), 2)
                if high >= target:
                    reason = "take_profit"
                    fill = max(open_price, target) if open_price is not None else target
            if reason is None or fill is None:
                continue
            sell_all(day, day_index, symbol, fill * (1 - settings.slippage), reason)

    for day_index, day in enumerate(days):
        run_exit_rules(day, day_index)
        for signal_date, targets in exec_map.get(day, []):
            weights = _normalized_targets(targets)
            reason_map = {item.symbol: item.reason_codes for item in targets}
            prices = {symbol: price_at(day, symbol) for symbol in set(weights) | set(holdings)}
            equity_open = cash
            for symbol, (qty, _) in holdings.items():
                price = prices.get(symbol)
                if price:
                    equity_open += qty * price
            if exit_rules is not None:
                # 持有型：只补新入选标的，已持有不加仓；退出冷却期内不回补。
                slots = max(0, (top_n or len(weights) + len(holdings)) - len(holdings))
                for symbol, weight in sorted(
                    weights.items(), key=lambda item: item[1], reverse=True
                ):
                    if slots <= 0:
                        break
                    if symbol in holdings:
                        continue
                    if cooldown_until.get(symbol, -1) >= day_index:
                        continue
                    open_price = opens.get((day, symbol))
                    if open_price is None:
                        continue
                    price = open_price * (1 + settings.slippage)
                    target_value = weight * equity_open
                    target_qty = (
                        int(math.floor(target_value / price / settings.lot_size))
                        * settings.lot_size
                    )
                    affordable = (
                        int(math.floor(cash / (price * (1 + settings.fee)) / settings.lot_size))
                        * settings.lot_size
                    )
                    buy_qty = min(target_qty, affordable)
                    if buy_qty <= 0:
                        continue
                    amount = buy_qty * price
                    fee = _commission(amount, settings.fee)
                    cash -= amount + fee
                    holdings[symbol] = [buy_qty, amount]
                    entry_meta[symbol] = {
                        "index": day_index,
                        "price": price,
                        "stop": structural_stop(day_index, symbol, price),
                        "signal_date": signal_date,
                    }
                    trades.append(
                        {
                            "signal_date": signal_date,
                            "trade_date": day,
                            "symbol": symbol,
                            "side": "buy",
                            "quantity": buy_qty,
                            "price": price,
                            "fee": fee,
                            "amount": amount,
                            "reason": "signal",
                            "signal_reason": _signal_reason_text(reason_map.get(symbol)),
                        }
                    )
                    slots -= 1
                continue
            # 调仓型（未配置退出规则）：先清掉不在目标内的持仓，再降超配。
            for symbol in list(holdings):
                qty = int(holdings[symbol][0])
                if qty <= 0:
                    continue
                open_price = opens.get((day, symbol))
                if open_price is None:
                    continue  # 停牌无开盘价，保留持仓
                target_qty = 0
                if symbol in weights:
                    price = open_price * (1 + settings.slippage)
                    target_value = weights[symbol] * equity_open
                    target_qty = (
                        int(math.floor(target_value / price / settings.lot_size))
                        * settings.lot_size
                    )
                sell_qty = qty - target_qty if symbol in weights else qty
                if sell_qty <= 0:
                    continue
                price = open_price * (1 - settings.slippage)
                amount = sell_qty * price
                fee = _commission(amount, settings.fee) + amount * settings.stamp
                cash += amount - fee
                cost_total = holdings[symbol][1]
                avg_cost = cost_total / qty if qty else 0.0
                remaining = qty - sell_qty
                if remaining <= 0:
                    holdings.pop(symbol, None)
                else:
                    holdings[symbol] = [remaining, cost_total - avg_cost * sell_qty]
                meta = entry_meta.get(symbol) or {}
                trades.append(
                    {
                        "signal_date": signal_date,
                        "trade_date": day,
                        "symbol": symbol,
                        "side": "sell",
                        "quantity": sell_qty,
                        "price": price,
                        "fee": fee,
                        "amount": amount,
                        "reason": "rebalance",
                        "cost": round(avg_cost, 4),
                        "pnl": round((price - avg_cost) * sell_qty - fee, 2),
                        "holding_days": (
                            day_index - int(meta["index"]) if "index" in meta else None
                        ),
                    }
                )
                if remaining <= 0:
                    entry_meta.pop(symbol, None)
            # 买入：按目标权重排序，现金不够时按整手截断。
            for symbol, weight in sorted(weights.items(), key=lambda item: item[1], reverse=True):
                open_price = opens.get((day, symbol))
                if open_price is None:
                    continue
                price = open_price * (1 + settings.slippage)
                target_value = weight * equity_open
                target_qty = (
                    int(math.floor(target_value / price / settings.lot_size)) * settings.lot_size
                )
                current_qty = int(holdings.get(symbol, [0, 0.0])[0])
                buy_qty = target_qty - current_qty
                if buy_qty <= 0:
                    continue
                affordable = (
                    int(math.floor(cash / (price * (1 + settings.fee)) / settings.lot_size))
                    * settings.lot_size
                )
                buy_qty = min(buy_qty, affordable)
                if buy_qty <= 0:
                    continue
                amount = buy_qty * price
                fee = _commission(amount, settings.fee)
                cash -= amount + fee
                if symbol in holdings:
                    holdings[symbol][0] += buy_qty
                    holdings[symbol][1] += amount
                else:
                    holdings[symbol] = [buy_qty, amount]
                    entry_meta[symbol] = {
                        "index": day_index,
                        "price": price,
                        "stop": None,
                        "signal_date": signal_date,
                    }
                trades.append(
                    {
                        "signal_date": signal_date,
                        "trade_date": day,
                        "symbol": symbol,
                        "side": "buy",
                        "quantity": buy_qty,
                        "price": price,
                        "fee": fee,
                        "amount": amount,
                        "reason": "signal",
                        "signal_reason": _signal_reason_text(reason_map.get(symbol)),
                    }
                )

        market_value = 0.0
        for symbol, (qty, _) in holdings.items():
            close_price = closes.get((day, symbol))
            if close_price is not None:
                last_close[symbol] = close_price
            price = last_close.get(symbol)
            if price is not None:
                market_value += qty * price
        nav = cash + market_value
        peak = max(peak, nav)
        nav_rows.append(
            {
                "trade_date": day,
                "nav": nav,
                "cash": cash,
                "market_value": market_value,
                "drawdown": nav / peak - 1 if peak > 0 else 0.0,
            }
        )

    result = PaperResult(nav=nav_rows, trades=trades)
    result.positions = _positions(holdings, last_close, nav_rows[-1]["nav"] if nav_rows else 0.0)
    result.metrics = _metrics(nav_rows, trades, benchmark, days, settings)
    return result


def _positions(
    holdings: Mapping[str, Sequence[float]],
    last_close: Mapping[str, float],
    nav: float,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for symbol, (qty, cost_total) in holdings.items():
        if qty <= 0:
            continue
        price = last_close.get(symbol) or (cost_total / qty if qty else 0.0)
        market_value = qty * price
        rows.append(
            {
                "symbol": symbol,
                "quantity": int(qty),
                "avg_cost": cost_total / qty if qty else 0.0,
                "last_price": price,
                "market_value": market_value,
                "weight": market_value / nav if nav > 0 else 0.0,
            }
        )
    rows.sort(key=lambda item: item["market_value"], reverse=True)
    return rows


def _metrics(
    nav_rows: Sequence[dict[str, Any]],
    trades: Sequence[dict[str, Any]],
    benchmark: pd.Series | None,
    days: Sequence[date],
    settings: PaperSettings,
) -> dict[str, Any]:
    from quant.backtest.performance import PerformanceCalculator

    empty = _empty_metrics(settings.initial_cash)
    if len(nav_rows) < 2:
        return empty
    index = pd.DatetimeIndex([pd.Timestamp(row["trade_date"]) for row in nav_rows])
    nav_series = pd.Series([float(row["nav"]) for row in nav_rows], index=index, dtype=float)
    returns = nav_series.pct_change(fill_method=None).fillna(0.0)
    benchmark_returns: pd.Series | None = None
    if benchmark is not None and len(benchmark) > 1:
        aligned = benchmark.reindex(index).ffill()
        if aligned.notna().any():
            benchmark_returns = aligned.pct_change(fill_method=None).fillna(0.0)
    trade_dicts = [
        {
            "symbol": trade["symbol"],
            "side": trade["side"],
            "quantity": trade["quantity"],
            "price": trade["price"],
            "fee": trade["fee"],
        }
        for trade in trades
    ]
    calculator = PerformanceCalculator(risk_free_rate=settings.risk_free_rate)
    metrics = calculator.calculate_all_metrics(
        nav_curve=nav_series,
        daily_returns=returns,
        trades=trade_dicts,
        benchmark_returns=benchmark_returns,
    ).to_dict()
    metrics.update(
        {
            "final_nav": float(nav_rows[-1]["nav"]),
            "n_trades": len(trades),
            "n_rebalances": len({trade["signal_date"] for trade in trades}),
        }
    )
    return metrics


def _empty_metrics(initial_cash: float) -> dict[str, Any]:
    return {
        "total_return": 0.0,
        "annualized_return": 0.0,
        "sharpe_ratio": 0.0,
        "max_drawdown": 0.0,
        "information_ratio": 0.0,
        "turnover": 0.0,
        "volatility": 0.0,
        "win_rate": 0.0,
        "profit_loss_ratio": 0.0,
        "final_nav": initial_cash,
        "n_trades": 0,
        "n_rebalances": 0,
    }


# ---------------------------------------------------------------- 落库编排


@dataclass
class PaperRebuildSummary:
    strategy_id: int
    portfolio_id: int | None = None
    name: str = ""
    status: str = "active"
    nav_days: int = 0
    positions: int = 0
    trades: int = 0
    start_date: date | None = None
    end_date: date | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "portfolio_id": self.portfolio_id,
            "name": self.name,
            "status": self.status,
            "nav_days": self.nav_days,
            "positions": self.positions,
            "trades": self.trades,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "error": self.error,
        }


def _default_benchmark_loader(data_dir: Path) -> BenchmarkLoader:
    from quant.data.index_members import load_index_daily

    def load(code: str) -> pd.Series | None:
        frame = load_index_daily(data_dir, code)
        if frame is None or frame.empty or "close" not in frame.columns:
            return None
        series = pd.Series(
            numeric_series(frame["close"]).to_numpy(),
            index=pd.DatetimeIndex(pd.to_datetime(frame["trade_date"])),
            dtype=float,
        ).dropna()
        series = cast(pd.Series, series.loc[~series.index.duplicated(keep="last")]).sort_index()
        return series if len(series) > 1 else None

    return load


def _latest_signal_date(conn: Connection) -> date | None:
    with conn.cursor() as cur:
        cur.execute("SELECT max(trade_date) FROM strategy_signal")
        row = cur.fetchone()
    return row[0] if row else None


def _load_signals(
    conn: Connection,
    strategy_id: int,
    start: date,
    end: date,
) -> dict[date, list[PaperTarget]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, symbol, weight, reason_codes
            FROM strategy_signal
            WHERE strategy_id = %s AND trade_date >= %s AND trade_date <= %s
            ORDER BY trade_date, score DESC NULLS LAST, symbol
            """,
            (strategy_id, start, end),
        )
        rows = cur.fetchall()
    raw_codes = [_as_code_list(row[3]) for row in rows]
    labels = _factor_labels(conn, {code for codes in raw_codes for code in codes})
    result: dict[date, list[PaperTarget]] = {}
    for (trade_date, symbol, weight, _codes), codes in zip(rows, raw_codes, strict=True):
        value = float(weight) if weight is not None else None
        names = tuple(labels.get(code, code) for code in codes)
        result.setdefault(trade_date, []).append(PaperTarget(str(symbol), value, names))
    return result


def _as_code_list(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(item for item in (part.strip() for part in value.split(",")) if item)
    return tuple(str(item) for item in value if str(item).strip())


def _factor_labels(conn: Connection, codes: set[str]) -> dict[str, str]:
    """信号原因代码 → 因子展示名；查不到的名字保留原代码。"""
    if not codes:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name, display_name FROM factor_registry WHERE name = ANY(%s)",
            (sorted(codes),),
        )
        return {str(row[0]): str(row[1] or row[0]) for row in cur.fetchall()}


def _upsert_portfolio(
    conn: Connection,
    *,
    strategy_id: int,
    name: str,
    initial_cash: float,
    window_days: int,
    start_date: date | None,
    end_date: date | None,
    params: Mapping[str, Any],
    metrics: Mapping[str, Any],
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO paper_portfolio
              (strategy_id, name, status, initial_cash, window_days,
               start_date, end_date, params, metrics, nav_updated_at)
            VALUES (%s, %s, 'active', %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (strategy_id) DO UPDATE SET
              name = EXCLUDED.name,
              status = 'active',
              window_days = EXCLUDED.window_days,
              start_date = EXCLUDED.start_date,
              end_date = EXCLUDED.end_date,
              params = EXCLUDED.params,
              metrics = EXCLUDED.metrics,
              nav_updated_at = now(),
              updated_at = now()
            RETURNING portfolio_id
            """,
            (
                strategy_id,
                name,
                initial_cash,
                window_days,
                start_date,
                end_date,
                Jsonb(dict(params)),
                Jsonb(dict(metrics)),
            ),
        )
        return int(require_row(cur.fetchone())[0])


def _replace_rows(conn: Connection, portfolio_id: int, result: PaperResult) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM paper_portfolio_nav WHERE portfolio_id = %s", (portfolio_id,))
        cur.execute("DELETE FROM paper_portfolio_position WHERE portfolio_id = %s", (portfolio_id,))
        cur.execute("DELETE FROM paper_portfolio_trade WHERE portfolio_id = %s", (portfolio_id,))
        if result.nav:
            cur.executemany(
                """
                INSERT INTO paper_portfolio_nav
                  (portfolio_id, trade_date, nav, benchmark_nav, cash, market_value, drawdown)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    (
                        portfolio_id,
                        row["trade_date"],
                        row["nav"],
                        row.get("benchmark_nav"),
                        row["cash"],
                        row["market_value"],
                        row["drawdown"],
                    )
                    for row in result.nav
                ],
            )
        if result.positions:
            last_day = result.nav[-1]["trade_date"] if result.nav else None
            names = _stock_names(conn, [row["symbol"] for row in result.positions])
            industries = {
                row["symbol"]: _industry_name(conn, row["symbol"], last_day)
                for row in result.positions
            }
            cur.executemany(
                """
                INSERT INTO paper_portfolio_position
                  (portfolio_id, trade_date, symbol, name, industry, quantity,
                   avg_cost, last_price, market_value, weight)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    (
                        portfolio_id,
                        last_day,
                        row["symbol"],
                        names.get(row["symbol"]),
                        industries.get(row["symbol"]),
                        row["quantity"],
                        row["avg_cost"],
                        row["last_price"],
                        row["market_value"],
                        row["weight"],
                    )
                    for row in result.positions
                ],
            )
        if result.trades:
            cur.executemany(
                """
                INSERT INTO paper_portfolio_trade
                  (portfolio_id, signal_date, trade_date, symbol, side,
                   quantity, price, fee, amount, reason, cost, pnl, holding_days,
                   signal_reason)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    (
                        portfolio_id,
                        trade["signal_date"],
                        trade["trade_date"],
                        trade["symbol"],
                        trade["side"],
                        trade["quantity"],
                        trade["price"],
                        trade["fee"],
                        trade["amount"],
                        trade.get("reason"),
                        trade.get("cost"),
                        trade.get("pnl"),
                        trade.get("holding_days"),
                        trade.get("signal_reason"),
                    )
                    for trade in result.trades
                ],
            )


def _stock_names(conn: Connection, symbols: Sequence[str]) -> dict[str, str]:
    if not symbols:
        return {}
    with conn.cursor() as cur:
        cur.execute("SELECT symbol, name FROM stock WHERE symbol = ANY(%s)", (list(symbols),))
        return {str(row[0]): str(row[1] or "") for row in cur.fetchall()}


def _industry_name(conn: Connection, symbol: str, day: date | None) -> str | None:
    if day is None:
        return None
    try:
        mapping = get_industry_at(conn, symbol, day)
    except Exception:  # noqa: BLE001 - 行业缺失不应阻断组合落库
        return None
    return mapping.sw_name if mapping is not None else None


def rebuild_paper_portfolios(
    conn: Connection,
    data_dir: Path | str,
    *,
    trade_date: date | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    strategy_ids: Sequence[int] | None = None,
    bars_loader: BarLoader | None = None,
    benchmark_loader: BenchmarkLoader | None = None,
) -> list[dict[str, Any]]:
    """重算启用策略的模拟组合；返回逐组合摘要（含失败原因）。"""
    from quant.strategy.store import list_strategies

    data_path = Path(data_dir)
    if window_days <= 0:
        raise ValueError("window_days 必须为正")
    as_of = trade_date or _latest_signal_date(conn)
    strategies = [item for item in list_strategies(conn, "active") if not item.config.degraded]
    if strategy_ids is not None:
        wanted = set(int(item) for item in strategy_ids)
        strategies = [item for item in strategies if item.strategy_id in wanted]
    if not strategies:
        return []
    if as_of is None:
        return [
            PaperRebuildSummary(
                strategy_id=item.strategy_id, name=item.name, error="没有可用信号日期"
            ).to_dict()
            for item in strategies
        ]

    if bars_loader is None or benchmark_loader is None:
        from quant.pipeline.backend import DefaultBackend

        backend = DefaultBackend(conn, data_path)
        bars_loader = bars_loader or backend.price_bars
        benchmark_loader = benchmark_loader or _default_benchmark_loader(data_path)

    if strategy_ids is None:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE paper_portfolio SET status = 'retired', updated_at = now()
                WHERE status = 'active' AND strategy_id <> ALL(%s)
                """,
                ([item.strategy_id for item in strategies],),
            )

    summaries: list[dict[str, Any]] = []
    raw_start = as_of - timedelta(days=window_days * 2 + 20)
    for stored in strategies:
        summary = PaperRebuildSummary(strategy_id=stored.strategy_id, name=stored.name)
        config = stored.config
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT initial_cash FROM paper_portfolio WHERE strategy_id = %s",
                    (stored.strategy_id,),
                )
                row = cur.fetchone()
            initial_cash = float(row[0]) if row else float(config.backtest.initial_cash)
            try:
                rule = resolve_rule(conn, board="sh_main", trade_date=as_of)
            except RuleSetMissing as exc:
                summary.error = str(exc)
                summaries.append(summary.to_dict())
                continue
            settings = PaperSettings(
                initial_cash=initial_cash,
                fee=float(rule.commission_rate),
                stamp=float(rule.stamp_tax_rate),
                slippage=float(config.backtest.slippage),
            )
            signals_all = _load_signals(conn, stored.strategy_id, raw_start, as_of)
            benchmark = benchmark_loader(config.backtest.benchmark)
            if benchmark is not None:
                benchmark = cast(pd.Series, benchmark.loc[benchmark.index <= pd.Timestamp(as_of)])
                full_calendar = [_session_date(ts) for ts in benchmark.index]
            else:
                full_calendar = sorted(signals_all)
            if not full_calendar:
                summary.error = "没有交易日历"
                summaries.append(summary.to_dict())
                continue
            start = (
                full_calendar[-window_days]
                if len(full_calendar) >= window_days
                else full_calendar[0]
            )
            calendar = [day for day in full_calendar if day >= start]
            signals = {day: items for day, items in signals_all.items() if day >= start}
            symbols = sorted({item.symbol for items in signals.values() for item in items})
            if not symbols:
                portfolio_id = _upsert_portfolio(
                    conn,
                    strategy_id=stored.strategy_id,
                    name=stored.name,
                    initial_cash=initial_cash,
                    window_days=window_days,
                    start_date=start,
                    end_date=as_of,
                    params={
                        "benchmark": config.backtest.benchmark,
                        "window_days": window_days,
                        "cost_model": paper_cost_model(settings),
                    },
                    metrics=_empty_metrics(initial_cash),
                )
                _replace_rows(conn, portfolio_id, PaperResult())
                summary.portfolio_id = portfolio_id
                summary.start_date = start
                summary.end_date = as_of
                summaries.append(summary.to_dict())
                continue
            bars = bars_loader(symbols, start, as_of)
            if benchmark is None and not bars.empty:
                bar_days = sorted({_session_date(value) for value in bars["trade_date"]})
                calendar = [day for day in bar_days if start <= day <= as_of]
            result = simulate_paper(
                signals,
                bars,
                settings,
                benchmark=benchmark,
                calendar=calendar,
                exit_rules=config.exit_rules,
                top_n=int(config.selection.top_n),
            )
            _apply_benchmark(result, benchmark)
            portfolio_id = _upsert_portfolio(
                conn,
                strategy_id=stored.strategy_id,
                name=stored.name,
                initial_cash=initial_cash,
                window_days=window_days,
                start_date=start,
                end_date=as_of,
                params={
                    "benchmark": config.backtest.benchmark,
                    "window_days": window_days,
                    "cost_model": paper_cost_model(settings),
                },
                metrics=result.metrics,
            )
            _replace_rows(conn, portfolio_id, result)
            summary.portfolio_id = portfolio_id
            summary.nav_days = result.nav_days
            summary.positions = len(result.positions)
            summary.trades = len(result.trades)
            summary.start_date = start
            summary.end_date = as_of
        except Exception as exc:  # noqa: BLE001 - 单策略失败不阻断其他组合
            logger.warning("模拟组合 {} 重算失败：{}", stored.name, exc)
            summary.error = str(exc)
        summaries.append(summary.to_dict())
    return summaries


def _apply_benchmark(result: PaperResult, benchmark: pd.Series | None) -> None:
    """把基准收盘归一为同起点资金曲线，写入净值行。"""
    if benchmark is None or not result.nav:
        for row in result.nav:
            row["benchmark_nav"] = None
        return
    index = pd.DatetimeIndex([pd.Timestamp(row["trade_date"]) for row in result.nav])
    aligned = benchmark.reindex(index).ffill()
    base = float(aligned.dropna().iloc[0]) if aligned.notna().any() else 0.0
    initial_cash = float(result.nav[0]["nav"])
    for row, value in zip(result.nav, aligned, strict=False):
        row["benchmark_nav"] = (
            float(value) / base * initial_cash if base > 0 and pd.notna(value) else None
        )
