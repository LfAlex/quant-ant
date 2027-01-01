"""策略 walk-forward 复验（P2-9）。

固定策略当前配置，不做参数再拟合：每个折叠先在训练段回测做对照，
再到紧邻的检验段回测，汇总样本外收益/夏普/回撤与样本内外衰减。
结果落 strategy_walk_forward，供策略页与每周任务中心复验使用。
"""

from __future__ import annotations

import calendar
import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, LiteralString, Protocol, cast

import pandas as pd
from psycopg.connection import Connection

from quant.backtest.performance import PerformanceCalculator
from quant.backtest.strategy_runner import (
    REBALANCE_FREQUENCIES,
    StrategyBacktestResult,
    StrategyRunSettings,
    run_strategy_backtest,
)
from quant.core.jsonutil import jsonable
from quant.strategy.engine import ConfigurableStrategy

if TYPE_CHECKING:
    from quant.strategy.store import StoredStrategy

VERDICTS = ("pass", "warn", "fail")


class WalkForwardCancelled(Exception):
    """任务被用户取消（折叠之间检查）。"""


class BacktestInputs(Protocol):
    def backtest_inputs(
        self,
        config: Any,
        start: date,
        end: date,
        symbols: Sequence[str] | None = None,
    ) -> tuple[dict[str, pd.DataFrame], pd.DataFrame, pd.DataFrame, pd.DataFrame]: ...


def add_months(value: date, months: int) -> date:
    year = value.year + (value.month - 1 + months) // 12
    month = (value.month - 1 + months) % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


@dataclass(frozen=True)
class WalkForwardSettings:
    """复验窗口参数；默认覆盖最近 12 个月、4 个季度样本外窗口。"""

    train_months: int = 6
    test_months: int = 3
    folds: int = 4
    rebalance: str = "monthly"

    def __post_init__(self) -> None:
        if not 1 <= self.train_months <= 36:
            raise ValueError("train_months 必须在 1~36 之间")
        if not 1 <= self.test_months <= 12:
            raise ValueError("test_months 必须在 1~12 之间")
        if not 1 <= self.folds <= 12:
            raise ValueError("folds 必须在 1~12 之间")
        if self.rebalance not in REBALANCE_FREQUENCIES:
            raise ValueError(f"未知调仓频率 {self.rebalance!r}，可选 {list(REBALANCE_FREQUENCIES)}")

    @property
    def span_months(self) -> int:
        return self.train_months + self.test_months * self.folds

    def to_dict(self) -> dict[str, Any]:
        return {
            "train_months": self.train_months,
            "test_months": self.test_months,
            "folds": self.folds,
            "rebalance": self.rebalance,
        }


@dataclass(frozen=True)
class Fold:
    index: int
    train_start: date
    train_end: date
    test_start: date
    test_end: date

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "train_range": [self.train_start.isoformat(), self.train_end.isoformat()],
            "test_range": [self.test_start.isoformat(), self.test_end.isoformat()],
        }


def build_folds(anchor: date, settings: WalkForwardSettings) -> list[Fold]:
    """以 anchor 为样本外最后一天，按检验段长度向前滚动；返回由旧到新。"""
    folds: list[Fold] = []
    for offset in range(settings.folds - 1, -1, -1):
        test_end = add_months(anchor, -offset * settings.test_months)
        test_start = add_months(test_end, -settings.test_months) + timedelta(days=1)
        train_end = test_start - timedelta(days=1)
        train_start = add_months(train_end, -settings.train_months) + timedelta(days=1)
        folds.append(Fold(len(folds) + 1, train_start, train_end, test_start, test_end))
    return folds


@dataclass
class WalkForwardResult:
    folds: list[dict[str, Any]]
    summary: dict[str, Any]


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _run_range(
    strategy: ConfigurableStrategy,
    bars: pd.DataFrame,
    benchmark: pd.DataFrame,
    base: StrategyRunSettings,
    start: date,
    end: date,
    rebalance: str,
) -> StrategyBacktestResult:
    settings = StrategyRunSettings(
        start=start,
        end=end,
        initial_cash=base.initial_cash,
        lot_size=base.lot_size,
        fee=base.fee,
        stamp=base.stamp,
        slippage=base.slippage,
        participation_cap=base.participation_cap,
        deal=base.deal,
        impact_coef=base.impact_coef,
        max_impact=base.max_impact,
        risk_free_rate=base.risk_free_rate,
        dividend_tax_rate=base.dividend_tax_rate,
    )
    return run_strategy_backtest(strategy, bars, benchmark, settings, rebalance=rebalance)


def _metrics(result: StrategyBacktestResult) -> dict[str, Any]:
    metrics = result.metrics
    return {
        "total_return": _finite(metrics.total_return),
        "annualized_return": _finite(metrics.annualized_return),
        "sharpe": _finite(metrics.sharpe_ratio),
        "max_drawdown": _finite(metrics.max_drawdown),
        "fills": int(result.fills),
        "n_trades": len(result.trades),
        "n_signals": int(result.n_signals),
    }


def _mean(values: Sequence[float | None]) -> float | None:
    numbers = [value for value in values if value is not None]
    return round(sum(numbers) / len(numbers), 4) if numbers else None


def summarize(
    records: list[dict[str, Any]],
    test_returns: list[pd.Series],
    *,
    settings: WalkForwardSettings,
    anchor: date,
    window_start: date,
    risk_free_rate: float,
) -> dict[str, Any]:
    reasons: list[str] = []
    tested = [record for record in records if record["test"]["fills"] > 0]
    positive = sum(1 for record in records if (record["test"]["total_return"] or 0) > 0)
    positive_rate = round(positive / len(records), 4) if records else None
    no_trade_folds = len(records) - len(tested)

    oos_return: float | None = None
    oos_annualized: float | None = None
    oos_sharpe: float | None = None
    oos_drawdown: float | None = None
    if test_returns:
        combined = pd.concat(test_returns).sort_index()
        combined = cast(pd.Series, combined.loc[~combined.index.duplicated(keep="last")])
        nav = (1 + combined).cumprod()
        calculator = PerformanceCalculator(risk_free_rate=risk_free_rate)
        oos_return = _finite(calculator.calculate_total_return(nav))
        oos_annualized = _finite(calculator.calculate_annualized_return(nav))
        oos_sharpe = _finite(calculator.calculate_sharpe_ratio(combined))
        oos_drawdown = _finite(calculator.calculate_max_drawdown(nav))

    train_sharpe = _mean([record["train"]["sharpe"] for record in records])
    test_sharpe = _mean([record["test"]["sharpe"] for record in tested])
    decay = (
        round(train_sharpe - test_sharpe, 4)
        if train_sharpe is not None and test_sharpe is not None
        else None
    )

    if not records:
        verdict = "fail"
        reasons.append("滚动窗口内没有可执行的回测")
    elif not test_returns or not tested:
        verdict = "fail"
        reasons.append("样本外没有成交，策略可能已失效或因子近期缺数据")
    elif oos_sharpe is None:
        verdict = "warn"
        reasons.append("样本外收益序列不足，无法计算稳定指标")
    elif oos_sharpe <= -0.5 or (positive_rate or 0) < 0.34:
        verdict = "fail"
        if oos_sharpe <= -0.5:
            reasons.append(f"样本外夏普 {oos_sharpe:.2f} ≤ -0.5")
        if (positive_rate or 0) < 0.34:
            reasons.append(f"仅 {positive}/{len(records)} 个季度样本外为正")
    else:
        warn_reasons: list[str] = []
        if oos_sharpe <= 0:
            warn_reasons.append(f"样本外夏普 {oos_sharpe:.2f} ≤ 0")
        if (positive_rate or 0) < 0.6:
            warn_reasons.append(f"仅 {positive}/{len(records)} 个季度样本外为正")
        if decay is not None and decay >= 1.5:
            warn_reasons.append(f"样本内外夏普衰减 {decay:.2f} ≥ 1.5")
        verdict = "warn" if warn_reasons else "pass"
        reasons.extend(warn_reasons)
    if no_trade_folds:
        reasons.append(f"{no_trade_folds}/{len(records)} 个折叠样本外无成交，未计入夏普均值")

    return {
        "verdict": verdict,
        "reasons": reasons,
        "anchor": anchor.isoformat(),
        "window": {"start": window_start.isoformat(), "end": anchor.isoformat()},
        "folds": len(records),
        "positive_folds": positive,
        "positive_rate": positive_rate,
        "no_trade_folds": no_trade_folds,
        "oos_return": oos_return,
        "oos_annualized_return": oos_annualized,
        "oos_sharpe": oos_sharpe,
        "oos_max_drawdown": oos_drawdown,
        "avg_train_sharpe": train_sharpe,
        "avg_test_sharpe": test_sharpe,
        "sharpe_decay": decay,
        "total_fills": sum(record["test"]["fills"] for record in records),
        **settings.to_dict(),
    }


def run_walk_forward(
    stored: StoredStrategy,
    backend: BacktestInputs,
    anchor: date,
    settings: WalkForwardSettings,
    *,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> WalkForwardResult:
    folds = build_folds(anchor, settings)
    if not folds:
        return WalkForwardResult(
            folds=[],
            summary=summarize(
                [], [], settings=settings, anchor=anchor, window_start=anchor, risk_free_rate=0.03
            ),
        )
    start = folds[0].train_start
    panels, meta, bars, benchmark = backend.backtest_inputs(stored.config, start, anchor)
    strategy = ConfigurableStrategy(stored.config, factor_panels=panels, meta=meta)
    base = StrategyRunSettings.from_config(stored.config, start=start, end=anchor)

    records: list[dict[str, Any]] = []
    test_returns: list[pd.Series] = []
    total_steps = len(folds) * 2
    for fold in folds:
        if should_cancel is not None and should_cancel():
            raise WalkForwardCancelled("用户取消")
        if on_progress is not None:
            on_progress(
                (fold.index - 1) * 2,
                total_steps,
                f"折叠 {fold.index}/{len(folds)} 训练段 {fold.train_start}~{fold.train_end}",
            )
        train = _run_range(
            strategy,
            bars,
            benchmark,
            base,
            fold.train_start,
            fold.train_end,
            settings.rebalance,
        )
        if should_cancel is not None and should_cancel():
            raise WalkForwardCancelled("用户取消")
        if on_progress is not None:
            on_progress(
                (fold.index - 1) * 2 + 1,
                total_steps,
                f"折叠 {fold.index}/{len(folds)} 检验段 {fold.test_start}~{fold.test_end}",
            )
        test = _run_range(
            strategy,
            bars,
            benchmark,
            base,
            fold.test_start,
            fold.test_end,
            settings.rebalance,
        )
        if not test.daily_returns.empty:
            test_returns.append(test.daily_returns)
        records.append(
            {
                **fold.to_dict(),
                "train": _metrics(train),
                "test": _metrics(test),
            }
        )
    summary = summarize(
        records,
        test_returns,
        settings=settings,
        anchor=anchor,
        window_start=start,
        risk_free_rate=base.risk_free_rate,
    )
    return WalkForwardResult(folds=jsonable(records), summary=jsonable(summary))


# ---- 存储 ----


def insert_run(
    conn: Connection,
    *,
    strategy_id: int,
    strategy_name: str,
    params: dict[str, Any],
    task_id: int | None = None,
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO strategy_walk_forward (strategy_id, strategy_name, params, task_id)
            VALUES (%s, %s, %s, %s)
            RETURNING wf_id
            """,
            (
                strategy_id,
                strategy_name,
                json.dumps(jsonable(params), ensure_ascii=False),
                task_id,
            ),
        )
        row = cur.fetchone()
    if row is None:
        raise RuntimeError("strategy_walk_forward 插入未返回 wf_id")
    return int(row[0])


def finish_run(
    conn: Connection,
    wf_id: int,
    *,
    status: str,
    folds: list[dict[str, Any]] | None = None,
    summary: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    if status not in ("done", "failed", "cancelled"):
        raise ValueError(f"非法终态 {status!r}")
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE strategy_walk_forward
            SET status = %s, folds = %s, summary = %s, error = %s, finished_at = now()
            WHERE wf_id = %s
            """,
            (
                status,
                json.dumps(jsonable(folds or []), ensure_ascii=False),
                json.dumps(jsonable(summary or {}), ensure_ascii=False),
                error,
                wf_id,
            ),
        )


def _row(item: Sequence[Any], *, detail: bool = False) -> dict[str, Any]:
    row = {
        "wf_id": int(item[0]),
        "strategy_id": int(item[1]),
        "strategy_name": str(item[2]),
        "status": str(item[3]),
        "params": item[4] or {},
        "summary": item[5] or {},
        "error": item[6],
        "task_id": int(item[7]) if item[7] is not None else None,
        "started_at": item[8].isoformat() if item[8] is not None else None,
        "finished_at": item[9].isoformat() if item[9] is not None else None,
    }
    if detail:
        row["folds"] = item[10] or []
    return row


def list_runs(
    conn: Connection,
    *,
    strategy_id: int | None = None,
    limit: int = 50,
    owner_id: int | None = None,
) -> list[dict[str, Any]]:
    sql = (
        "SELECT w.wf_id, w.strategy_id, w.strategy_name, w.status, w.params, w.summary, "
        "w.error, w.task_id, w.started_at, w.finished_at FROM strategy_walk_forward w "
    )
    clauses: list[LiteralString] = []
    params: list[Any] = []
    if strategy_id is not None:
        clauses.append("w.strategy_id = %s")
        params.append(strategy_id)
    if owner_id is not None:
        sql += "JOIN strategy_config s ON s.strategy_id = w.strategy_id "
        clauses.append("s.owner_id = %s")
        params.append(owner_id)
    if clauses:
        sql += "WHERE " + " AND ".join(clauses) + " "
    sql += "ORDER BY w.wf_id DESC LIMIT %s"
    params.append(max(1, min(int(limit), 200)))
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
    return [_row(row) for row in rows]


def get_run(conn: Connection, wf_id: int) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT wf_id, strategy_id, strategy_name, status, params, summary, error, task_id,
                   started_at, finished_at, folds
            FROM strategy_walk_forward WHERE wf_id = %s
            """,
            (wf_id,),
        )
        row = cur.fetchone()
    return _row(row, detail=True) if row is not None else None
