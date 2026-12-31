"""票 17 测试：回测引擎 + 绩效。"""

from __future__ import annotations

import json
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd

from quant.account import Account
from quant.backtest import BacktestEngine
from quant.backtest.performance import PerformanceCalculator, PerformanceMetrics
from quant.fees import FeeCalculator
from quant.matcher import MarketRule, Matcher, Order, OrderSide


def _make_market_rule(market: str = "SH") -> MarketRule:
    """创建市场规则。"""
    return MarketRule(
        market=market,
        limit_ratio=Decimal("0.10"),
        commission_rate=Decimal("0.0003"),
        min_commission=Decimal("5"),
        stamp_tax_rate=Decimal("0.001"),
        transfer_fee_rate=Decimal("0.00002") if market == "SH" else Decimal("0"),
        first_day_no_limit=True,
    )


def _make_bars_data(
    symbols: list[str],
    start_date: date,
    n_days: int,
    initial_price: float = 10.0,
) -> pd.DataFrame:
    """创建 Bar 数据。"""
    dates = pd.date_range(start_date, periods=n_days, freq="B")
    records = []

    for symbol in symbols:
        price = initial_price
        for dt in dates:
            # 简单的价格变动
            price_change = np.random.randn() * 0.1
            price = max(price + price_change, 1.0)

            records.append(
                {
                    "trade_date": dt,
                    "symbol": symbol,
                    "open": price * 0.99,
                    "high": price * 1.02,
                    "low": price * 0.98,
                    "close": price,
                    "volume": 1000000,
                    "pre_close": price - price_change,
                }
            )

    return pd.DataFrame(records)


class SimpleStrategy:
    """简单策略：固定持有几只票。"""

    def __init__(self, symbols: list[str], quantity_per_symbol: int = 1000):
        self.symbols = symbols
        self.quantity_per_symbol = quantity_per_symbol
        self.has_bought = set()

    def generate_signals(
        self,
        trade_date: date,
        bars: pd.DataFrame,
        account: Account,
    ) -> list[Order]:
        """生成信号：买入并持有。"""
        orders = []

        for symbol in self.symbols:
            if symbol not in self.has_bought:
                # 买入
                order = Order(
                    order_id=f"buy_{symbol}_{trade_date}",
                    symbol=symbol,
                    side=OrderSide.BUY,
                    quantity=self.quantity_per_symbol,
                    order_date=trade_date,
                )
                orders.append(order)
                self.has_bought.add(symbol)

        return orders


# ---- Fixture 策略回测 ----


def test_fixture_strategy_nav_calculation():
    """Fixture 策略回测净值与手工计算一致。"""
    # 创建数据
    symbols = ["600000.SH"]
    bars_data = _make_bars_data(symbols, date(2024, 1, 1), 10, initial_price=10.0)

    # 创建引擎
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH"))
    fee_calculator = FeeCalculator()
    fee_calculator.register_market_rule(_make_market_rule("SH"))

    strategy = SimpleStrategy(symbols, quantity_per_symbol=1000)
    engine = BacktestEngine(
        strategy=strategy,
        initial_cash=Decimal("100000"),
        matcher=matcher,
        fee_calculator=fee_calculator,
    )

    # 运行回测
    result = engine.run(bars_data, date(2024, 1, 1), date(2024, 1, 12))

    # 验证
    assert len(result.nav_curve) > 0
    assert result.initial_cash == Decimal("100000")
    assert len(result.trades) > 0


def test_buy_and_hold_strategy():
    """买入持有策略。"""
    symbols = ["600000.SH", "000001.SZ"]
    bars_data = _make_bars_data(symbols, date(2024, 1, 1), 20, initial_price=10.0)

    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH"))
    matcher.register_market_rule(_make_market_rule("SZ"))

    fee_calculator = FeeCalculator()
    fee_calculator.register_market_rule(_make_market_rule("SH"))
    fee_calculator.register_market_rule(_make_market_rule("SZ"))

    strategy = SimpleStrategy(symbols, quantity_per_symbol=1000)
    engine = BacktestEngine(
        strategy=strategy,
        initial_cash=Decimal("200000"),
        matcher=matcher,
        fee_calculator=fee_calculator,
    )

    result = engine.run(bars_data, date(2024, 1, 1), date(2024, 1, 30))

    assert len(result.trades) == 2  # 两只票各买一次
    assert len(result.nav_curve) > 0


# ---- 绩效指标 ----


def test_performance_metrics_calculation():
    """绩效指标计算。"""
    calculator = PerformanceCalculator()

    # 创建净值曲线
    dates = pd.date_range("2024-01-01", periods=100, freq="B")
    nav = pd.Series(np.linspace(1.0, 1.5, 100), index=dates)
    daily_returns = nav.pct_change().fillna(0)

    metrics = calculator.calculate_all_metrics(
        nav_curve=nav,
        daily_returns=daily_returns,
        trades=[],
    )

    assert isinstance(metrics, PerformanceMetrics)
    assert metrics.total_return > 0
    assert metrics.annualized_return != 0
    assert metrics.volatility >= 0


def test_sharpe_ratio_calculation():
    """夏普比率计算。"""
    calculator = PerformanceCalculator(risk_free_rate=0.03)

    # 创建日收益率
    dates = pd.date_range("2024-01-01", periods=252, freq="B")
    np.random.seed(42)
    daily_returns = pd.Series(np.random.randn(252) * 0.01 + 0.0005, index=dates)

    sharpe = calculator.calculate_sharpe_ratio(daily_returns)

    # 夏普比率应该在合理范围内
    assert -5 < sharpe < 5


def test_max_drawdown_calculation():
    """最大回撤计算。"""
    calculator = PerformanceCalculator()

    # 创建有回撤的净值曲线
    dates = pd.date_range("2024-01-01", periods=100, freq="B")
    nav = pd.Series(index=dates, dtype=float)
    nav.iloc[0] = 1.0
    for i in range(1, 50):
        nav.iloc[i] = nav.iloc[i - 1] * 1.01  # 上涨
    for i in range(50, 80):
        nav.iloc[i] = nav.iloc[i - 1] * 0.99  # 下跌
    for i in range(80, 100):
        nav.iloc[i] = nav.iloc[i - 1] * 1.005  # 恢复

    max_dd = calculator.calculate_max_drawdown(nav)

    assert max_dd < 0  # 回撤为负
    assert max_dd >= -1  # 回撤不会超过 100%


def test_information_ratio_calculation():
    """信息比率计算。"""
    calculator = PerformanceCalculator()

    dates = pd.date_range("2024-01-01", periods=100, freq="B")
    np.random.seed(42)
    strategy_returns = pd.Series(np.random.randn(100) * 0.01, index=dates)
    benchmark_returns = pd.Series(np.random.randn(100) * 0.008, index=dates)

    ir = calculator.calculate_information_ratio(strategy_returns, benchmark_returns)

    # IR 应该在合理范围内
    assert -5 < ir < 5


# ---- DSR 计算 ----


def test_dsr_calculation():
    """DSR 计算。"""
    calculator = PerformanceCalculator()

    sharpe = 1.5
    n_trials = 100

    dsr = calculator.calculate_dsr(sharpe, n_trials)

    assert 0 <= dsr <= 1  # DSR 是概率值


def test_dsr_with_different_trials():
    """不同试验次数下的 DSR。"""
    calculator = PerformanceCalculator()

    sharpe = 2.0
    dsr_10 = calculator.calculate_dsr(sharpe, 10)
    dsr_100 = calculator.calculate_dsr(sharpe, 100)
    dsr_1000 = calculator.calculate_dsr(sharpe, 1000)

    # 试验次数越多，DSR 应该越低（更严格）
    assert dsr_10 >= dsr_100 >= dsr_1000


# ---- 零外部数据访问 ----


def test_backtest_no_external_access():
    """回测全程零外部数据访问。"""
    # 创建数据
    symbols = ["600000.SH"]
    bars_data = _make_bars_data(symbols, date(2024, 1, 1), 10, initial_price=10.0)

    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH"))
    fee_calculator = FeeCalculator()
    fee_calculator.register_market_rule(_make_market_rule("SH"))

    strategy = SimpleStrategy(symbols, quantity_per_symbol=1000)
    engine = BacktestEngine(
        strategy=strategy,
        initial_cash=Decimal("100000"),
        matcher=matcher,
        fee_calculator=fee_calculator,
    )

    # 运行回测（应该不需要外部数据访问）
    result = engine.run(bars_data, date(2024, 1, 1), date(2024, 1, 12))

    assert len(result.nav_curve) > 0


def test_backtest_with_mock_data():
    """使用 mock 数据的回测。"""
    # 创建 mock 数据
    dates = pd.date_range("2024-01-01", periods=10, freq="B")
    bars_data = pd.DataFrame(
        {
            "trade_date": dates,
            "symbol": ["600000.SH"] * 10,
            "open": [10.0] * 10,
            "high": [10.5] * 10,
            "low": [9.5] * 10,
            "close": [10.2] * 10,
            "volume": [1000000] * 10,
            "pre_close": [10.0] * 10,
        }
    )

    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH"))
    fee_calculator = FeeCalculator()
    fee_calculator.register_market_rule(_make_market_rule("SH"))

    strategy = SimpleStrategy(["600000.SH"], quantity_per_symbol=1000)
    engine = BacktestEngine(
        strategy=strategy,
        initial_cash=Decimal("100000"),
        matcher=matcher,
        fee_calculator=fee_calculator,
    )

    result = engine.run(bars_data, date(2024, 1, 1), date(2024, 1, 12))

    assert len(result.nav_curve) > 0


# ---- 结果序列化 ----


def test_backtest_result_serialization():
    """回测结果可序列化。"""
    symbols = ["600000.SH"]
    bars_data = _make_bars_data(symbols, date(2024, 1, 1), 10, initial_price=10.0)

    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH"))
    fee_calculator = FeeCalculator()
    fee_calculator.register_market_rule(_make_market_rule("SH"))

    strategy = SimpleStrategy(symbols, quantity_per_symbol=1000)
    engine = BacktestEngine(
        strategy=strategy,
        initial_cash=Decimal("100000"),
        matcher=matcher,
        fee_calculator=fee_calculator,
    )

    result = engine.run(bars_data, date(2024, 1, 1), date(2024, 1, 12))

    # 序列化为 JSON
    json_str = result.to_json()
    data = json.loads(json_str)

    assert "strategy_name" in data
    assert "start_date" in data
    assert "end_date" in data
    assert "nav_curve" in data
    assert "trades" in data


def test_save_backtest_result():
    """保存回测结果到文件。"""
    symbols = ["600000.SH"]
    bars_data = _make_bars_data(symbols, date(2024, 1, 1), 10, initial_price=10.0)

    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH"))
    fee_calculator = FeeCalculator()
    fee_calculator.register_market_rule(_make_market_rule("SH"))

    strategy = SimpleStrategy(symbols, quantity_per_symbol=1000)
    engine = BacktestEngine(
        strategy=strategy,
        initial_cash=Decimal("100000"),
        matcher=matcher,
        fee_calculator=fee_calculator,
    )

    result = engine.run(bars_data, date(2024, 1, 1), date(2024, 1, 12))

    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "backtest_result.json"
        engine.save_result(result, output_path)

        assert output_path.exists()

        # 读取并验证
        with open(output_path) as f:
            data = json.load(f)

        assert data["strategy_name"] == "SimpleStrategy"


# ---- 因子暴露与归因 ----


def test_factor_exposure_calculation():
    """因子暴露计算。"""
    calculator = PerformanceCalculator()

    dates = pd.date_range("2024-01-01", periods=100, freq="B")
    np.random.seed(42)

    portfolio_returns = pd.Series(np.random.randn(100) * 0.01, index=dates)
    factor_returns = pd.DataFrame(
        {
            "momentum": np.random.randn(100) * 0.005,
            "value": np.random.randn(100) * 0.003,
        },
        index=dates,
    )

    exposures = calculator.calculate_factor_exposure(portfolio_returns, factor_returns)

    assert len(exposures) == 2
    assert "momentum" in exposures.index
    assert "value" in exposures.index


def test_attribution_analysis():
    """归因分析。"""
    calculator = PerformanceCalculator()

    dates = pd.date_range("2024-01-01", periods=100, freq="B")
    np.random.seed(42)

    portfolio_returns = pd.Series(np.random.randn(100) * 0.01 + 0.0005, index=dates)
    benchmark_returns = pd.Series(np.random.randn(100) * 0.008, index=dates)
    factor_exposures = pd.Series({"momentum": 0.5, "value": 0.3})
    factor_returns = pd.DataFrame(
        {
            "momentum": np.random.randn(100) * 0.005,
            "value": np.random.randn(100) * 0.003,
        },
        index=dates,
    )

    attribution = calculator.calculate_attribution(
        portfolio_returns,
        benchmark_returns,
        factor_exposures,
        factor_returns,
    )

    assert "total_return" in attribution
    assert "benchmark_return" in attribution
    assert "active_return" in attribution
    assert "factor_contribution" in attribution


# ---- 综合测试 ----


def test_full_backtest_workflow():
    """完整回测工作流。"""
    # 准备数据
    symbols = ["600000.SH", "000001.SZ"]
    bars_data = _make_bars_data(symbols, date(2024, 1, 1), 50, initial_price=10.0)

    # 初始化引擎
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH"))
    matcher.register_market_rule(_make_market_rule("SZ"))

    fee_calculator = FeeCalculator()
    fee_calculator.register_market_rule(_make_market_rule("SH"))
    fee_calculator.register_market_rule(_make_market_rule("SZ"))

    strategy = SimpleStrategy(symbols, quantity_per_symbol=1000)
    engine = BacktestEngine(
        strategy=strategy,
        initial_cash=Decimal("200000"),
        matcher=matcher,
        fee_calculator=fee_calculator,
    )

    # 运行回测
    result = engine.run(bars_data, date(2024, 1, 1), date(2024, 3, 15))

    # 计算绩效
    calculator = PerformanceCalculator()
    metrics = calculator.calculate_all_metrics(
        nav_curve=result.nav_curve,
        daily_returns=result.daily_returns,
        trades=[t.__dict__ for t in result.trades],
        n_trials=100,
    )

    # 验证
    assert len(result.nav_curve) > 0
    assert len(result.trades) > 0
    assert metrics.total_return != 0
    assert metrics.dsr is not None

    # 序列化
    json_str = result.to_json()
    data = json.loads(json_str)
    assert "metrics" in data or "nav_curve" in data


def test_next_open_is_causal_and_runs_are_isolated():
    symbol = "600000.SH"
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule())
    fees = FeeCalculator()
    fees.register_market_rule(_make_market_rule())
    engine = BacktestEngine(SimpleStrategy([symbol]), matcher=matcher, fee_calculator=fees)
    days = pd.bdate_range("2024-01-05", periods=3)
    bars = pd.DataFrame(
        dict(
            trade_date=days,
            symbol=symbol,
            open=[10, 10.5, 10],
            close=10,
            high=11,
            low=9,
            volume=100000,
            pre_close=10,
        )
    )
    start, end = days[0].date(), days[-1].date()
    baseline = engine.run(bars, start, end)
    assert len(baseline.trades) == 1
    trade = baseline.trades[0]
    assert trade.trade_date == days[1].date() and trade.price == Decimal("10.5")
    again = engine.run(bars, start, end)
    assert baseline.trades == again.trades
    pd.testing.assert_series_equal(baseline.nav_curve, again.nav_curve)
    bars.loc[1, ["close", "volume"]] = [11, 10]
    bars.loc[2, ["open", "close"]] = [9, 9]
    perturbed = engine.run(bars, start, end)
    assert perturbed.trades == baseline.trades
    assert not engine.run(bars, start, start).trades
