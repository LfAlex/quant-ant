"""绩效指标：FIFO 胜率/盈亏比与 DSR 边界。"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.backtest.performance import PerformanceCalculator


def _trade(symbol: str, side: str, quantity: int, price: float, fee: float = 0.0) -> dict:
    return {
        "symbol": symbol,
        "side": side,
        "quantity": quantity,
        "price": price,
        "fee": fee,
    }


def test_win_rate_and_profit_loss_ratio_from_fifo_round_trips():
    calculator = PerformanceCalculator()
    trades = [
        _trade("A", "buy", 100, 10.0, fee=1.0),
        _trade("A", "sell", 100, 12.0, fee=1.0),  # 盈利
        _trade("B", "buy", 100, 20.0, fee=1.0),
        _trade("B", "sell", 100, 18.0, fee=1.0),  # 亏损
        _trade("C", "buy", 200, 5.0, fee=1.0),
        _trade("C", "sell", 200, 6.0, fee=1.0),  # 盈利
    ]

    assert calculator.calculate_win_rate(trades) == 2 / 3
    ratio = calculator.calculate_profit_loss_ratio(trades)
    assert ratio > 0
    # 平均盈利 / 平均亏损；两笔约 +198、一笔约 -202，比值接近 1。
    assert 0.5 < ratio < 2.0


def test_fifo_matches_partial_sells_against_oldest_lots():
    calculator = PerformanceCalculator()
    trades = [
        _trade("A", "buy", 100, 10.0),
        _trade("A", "buy", 100, 20.0),
        _trade("A", "sell", 100, 15.0),  # 匹配第一批，盈利 500
        _trade("A", "sell", 100, 15.0),  # 匹配第二批，亏损 500
    ]

    assert calculator.calculate_win_rate(trades) == 0.5
    # 一盈一亏且金额相等 → 盈亏比 1.0。
    assert calculator.calculate_profit_loss_ratio(trades) == 1.0


def test_partial_close_carries_cost_proportionally_and_excludes_open_lot():
    calculator = PerformanceCalculator()
    trades = [
        _trade("A", "buy", 100, 10.0, fee=1.0),
        _trade("A", "sell", 50, 12.0, fee=0.5),  # 盈利，剩余 50 股未平仓
    ]

    assert calculator.calculate_win_rate(trades) == 1.0
    # 无亏损配对 → 盈亏比没有分母。
    assert calculator.calculate_profit_loss_ratio(trades) == 0.0


def test_same_day_round_trips_are_counted_independently():
    calculator = PerformanceCalculator()
    trades = [
        _trade("A", "buy", 100, 10.0),
        _trade("A", "sell", 100, 11.0),
        _trade("A", "buy", 100, 10.0),
        _trade("A", "sell", 100, 9.0),
    ]

    assert calculator.calculate_win_rate(trades) == 0.5
    assert calculator.calculate_profit_loss_ratio(trades) == 1.0


def test_open_positions_do_not_count_toward_win_rate():
    calculator = PerformanceCalculator()
    trades = [_trade("A", "buy", 100, 10.0)]

    assert calculator.calculate_win_rate(trades) == 0.0
    assert calculator.calculate_profit_loss_ratio(trades) == 0.0


def test_dsr_requires_more_than_one_trial():
    calculator = PerformanceCalculator()

    assert calculator.calculate_dsr(1.0, n_trials=1) == 0.0
    assert 0.0 < calculator.calculate_dsr(1.0, n_trials=10) < 1.0


def test_all_metrics_uses_real_win_rate():
    calculator = PerformanceCalculator()
    nav = pd.Series([1.0, 1.05, 1.02], index=pd.date_range("2024-01-01", periods=3))
    returns = nav.pct_change().fillna(0.0)
    trades = [
        _trade("A", "buy", 100, 10.0),
        _trade("A", "sell", 100, 11.0),
        _trade("A", "buy", 100, 10.0),
        _trade("A", "sell", 100, 9.0),
    ]

    metrics = calculator.calculate_all_metrics(nav, returns, trades)

    assert metrics.win_rate == 0.5
    assert metrics.profit_loss_ratio > 0


def test_benchmark_and_active_returns_are_interval_cumulative():
    calculator = PerformanceCalculator()
    index = pd.date_range("2024-01-01", periods=3)
    nav = pd.Series([1.0, 1.1, 1.2], index=index)
    returns = nav.pct_change().fillna(0.0)
    benchmark = pd.Series([0.0, 0.1, 0.05], index=index)

    metrics = calculator.calculate_all_metrics(nav, returns, [], benchmark_returns=benchmark)

    assert metrics.benchmark_return == pytest.approx(1.1 * 1.05 - 1)
    assert metrics.active_return == pytest.approx(0.2 - (1.1 * 1.05 - 1))
    payload = metrics.to_dict()
    assert payload["benchmark_return"] == pytest.approx(metrics.benchmark_return)
    assert payload["active_return"] == pytest.approx(metrics.active_return)


def test_without_benchmark_returns_active_fields_are_zero():
    calculator = PerformanceCalculator()
    nav = pd.Series([1.0, 1.1], index=pd.date_range("2024-01-01", periods=2))
    returns = nav.pct_change().fillna(0.0)

    metrics = calculator.calculate_all_metrics(nav, returns, [])

    assert metrics.benchmark_return == 0.0
    assert metrics.active_return == 0.0
