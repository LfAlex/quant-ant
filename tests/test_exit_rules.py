"""退出规则测试：持有型模式、止损/止盈/持有到期/冷却期与退出原因。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant.backtest.strategy_runner import (
    EXIT_REASON_LABELS,
    StrategyRunSettings,
    run_strategy_backtest,
)
from quant.strategy.config import ExitRules, StrategyConfig, validate_strategy_config
from quant.strategy.engine import ConfigurableStrategy

DATES = pd.bdate_range("2024-01-02", periods=30)
SYMBOLS = ["600000.SH", "600001.SH", "600002.SH"]


def _date(index: int) -> date:
    return DATES[index].date()


def _config(*, top_n: int = 1, exit_rules: ExitRules | None = None) -> StrategyConfig:
    payload = {
        "name": "退出规则测试",
        "factors": [{"name": "test_score", "weight": 1.0}],
        "selection": {"top_n": top_n, "weighting": "equal"},
        "backtest": {
            "start": _date(0).isoformat(),
            "end": _date(len(DATES) - 1).isoformat(),
        },
    }
    if exit_rules is not None:
        payload["exit_rules"] = exit_rules.model_dump()
    return StrategyConfig.model_validate(payload, context={"known_factors": {"test_score"}})


def _bars(overrides: dict[tuple[int, str], dict[str, float]] | None = None) -> pd.DataFrame:
    rows = []
    overrides = overrides or {}
    for index, day in enumerate(DATES):
        for symbol in SYMBOLS:
            row = {
                "trade_date": day,
                "symbol": symbol,
                "open": 10.0,
                "high": 10.2,
                "low": 9.8,
                "close": 10.0,
                "volume": 5_000_000.0,
            }
            row.update(overrides.get((index, symbol), {}))
            rows.append(row)
    return pd.DataFrame(rows)


def _meta() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": 100.0,
            "industry": "电子",
            "roe": 0.20,
            "debt_ratio": 0.4,
        },
        index=pd.MultiIndex.from_product([DATES, SYMBOLS], names=["trade_date", "symbol"]),
    )


def _scores(*, switch_at: int | None = None) -> pd.DataFrame:
    """A 默认居首；给定 switch_at 后由 B 接替，模拟掉出 TopN。"""
    panel = pd.DataFrame({"600000.SH": 1.0, "600001.SH": 0.9, "600002.SH": 0.5}, index=DATES)
    if switch_at is not None:
        panel.loc[DATES[switch_at] :, "600000.SH"] = 0.1
    return panel


def _run(
    *,
    scores: pd.DataFrame,
    bars: pd.DataFrame,
    exit_rules: ExitRules | None = None,
    top_n: int = 1,
):
    config = _config(top_n=top_n, exit_rules=exit_rules)
    strategy = ConfigurableStrategy(config, factor_panels={"test_score": scores}, meta=_meta())
    settings = StrategyRunSettings(
        start=_date(0),
        end=_date(len(DATES) - 1),
        slippage=0.0,
        impact_coef=0.0,
        max_impact=0.0,
    )
    benchmark = pd.Series(3000.0, index=DATES)
    return run_strategy_backtest(strategy, bars, benchmark, settings, rebalance="daily")


def _trades(result, side: str) -> list[dict]:
    return [trade for trade in result.trades if trade["side"] == side]


def _first_buy_price(result) -> float:
    return pytest.approx(_trades(result, "buy")[0]["price"], abs=0.01)


# ---- 配置校验 ----


def test_exit_rules_validation() -> None:
    assert ExitRules(stop_loss=0.1).stop_loss == 0.1
    assert ExitRules(max_holding_days=10, cooldown_days=3).cooldown_days == 3
    assert ExitRules(stop_loss_mode="candle_low", take_profit_r=2.0).stop_loss_mode == "candle_low"

    with pytest.raises(ValueError, match="至少配置"):
        ExitRules()
    with pytest.raises(ValueError, match="take_profit_r 需要"):
        ExitRules(take_profit_r=2.0)
    # 票 86：趋势/突破预设不再用固定 R 止盈，candle_low 可只保留止损
    assert ExitRules(stop_loss_mode="candle_low", stop_loss=0.06).take_profit_r is None
    with pytest.raises(ValueError):
        ExitRules(stop_loss=0.6)

    errors = validate_strategy_config(
        {
            "name": "x",
            "factors": [{"name": "test_score", "weight": 1.0}],
            "exit_rules": {"take_profit_r": 2.0},
        },
        known_factors={"test_score"},
    )
    assert any("take_profit_r 需要" in message for message in errors)
    assert EXIT_REASON_LABELS["stop_loss"] == "止损"


# ---- 持有型模式 ----


def test_hold_mode_keeps_dropped_symbol_until_rule_triggers() -> None:
    result = _run(
        scores=_scores(switch_at=20),
        bars=_bars(),
        exit_rules=ExitRules(stop_loss=0.5),
    )

    assert [trade["symbol"] for trade in _trades(result, "buy")] == ["600000.SH"]
    assert _trades(result, "buy")[0]["reason"] == "signal"
    assert _trades(result, "sell") == []
    payload = result.to_dict()
    assert payload["exit_rules"]["stop_loss"] == 0.5
    assert payload["exit_reasons"] == {}


def test_rebalance_mode_sells_dropped_symbol() -> None:
    result = _run(scores=_scores(switch_at=20), bars=_bars())

    sells = _trades(result, "sell")
    assert [trade["symbol"] for trade in sells] == ["600000.SH"]
    assert sells[0]["exit_reason"] == "rebalance"
    assert _trades(result, "buy")[0]["reason"] == "rebalance"
    payload = result.to_dict()
    assert payload["exit_rules"] is None
    assert payload["exit_reasons"] == {"rebalance": 1}


# ---- 止损 / 止盈 ----


def test_stop_loss_fills_at_trigger_when_touched_intraday() -> None:
    bars = _bars(
        {
            # Keep the stop fill above the daily lower limit.
            (9, "600000.SH"): {"low": 9.6, "close": 9.6},
            (10, "600000.SH"): {
                "open": 9.5,
                "high": 9.6,
                "low": 8.8,
                "close": 9.2,
            },
        }
    )
    result = _run(
        scores=_scores(switch_at=11),
        bars=bars,
        exit_rules=ExitRules(stop_loss=0.10),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    trade = sells[0]
    assert trade["symbol"] == "600000.SH"
    assert trade["exit_reason"] == "stop_loss"
    assert trade["trade_date"] == _date(10).isoformat()
    assert trade["price"] == pytest.approx(9.0)
    assert result.exit_reasons == {"stop_loss": 1}


def test_stop_loss_gap_down_fills_below_trigger() -> None:
    bars = _bars(
        {
            # Keep the stop fill above the daily lower limit.
            (9, "600000.SH"): {"low": 9.3, "close": 9.3},
            (10, "600000.SH"): {
                "open": 8.5,
                "high": 9.2,
                "low": 8.4,
                "close": 9.1,
            },
        }
    )
    result = _run(
        scores=_scores(switch_at=11),
        bars=bars,
        exit_rules=ExitRules(stop_loss=0.10),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "stop_loss"
    assert sells[0]["price"] == pytest.approx(8.5)


def test_experimental_scale_out_sells_once_and_tracks_remaining_position() -> None:
    symbol = SYMBOLS[0]
    bars = _bars(
        {
            (index, symbol): {"open": 10.7, "high": 11.3, "low": 10.5, "close": 10.8}
            for index in (10, 11)
        }
    )
    rules = ExitRules(
        stop_loss=0.1, take_profit_r=1, trailing_take_profit="breakeven", exit_stack=["trailing"]
    )
    strategy = ConfigurableStrategy(
        _config(exit_rules=rules), {"test_score": _scores(switch_at=11)}, _meta()
    )
    settings = StrategyRunSettings(
        start=_date(0), end=_date(15), slippage=0, impact_coef=0, experimental_scale_out=True
    )
    result = run_strategy_backtest(
        strategy, bars, pd.Series(3000.0, index=DATES), settings, rebalance="daily"
    )
    sales = [trade for trade in _trades(result, "sell") if trade["symbol"] == symbol]
    assert [trade["exit_reason"] for trade in sales] == ["take_profit", "trailing_stop"]
    bought = _trades(result, "buy")[0]["quantity"]
    assert sales[0]["quantity"] == bought // 200 * 100
    assert sum(trade["quantity"] for trade in sales) == bought


def test_take_profit_uses_r_multiple_of_stop_distance() -> None:
    bars = _bars(
        {
            (10, "600000.SH"): {
                "open": 10.6,
                "high": 11.3,
                "low": 10.5,
                "close": 10.8,
            },
        }
    )
    result = _run(
        scores=_scores(switch_at=11),
        bars=bars,
        exit_rules=ExitRules(stop_loss=0.10, take_profit_r=1.0),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "take_profit"
    # 成本 10.0，止损 9.0，1R 止盈 = 11.0；开盘 10.6 触发后按 11.0 成交
    assert sells[0]["price"] == pytest.approx(11.0)
    assert result.exit_reasons == {"take_profit": 1}


# ---- 前侧阳线结构止损 ----


def test_structural_stop_uses_prior_bullish_candle_low() -> None:
    bars = _bars(
        {
            (0, "600000.SH"): {
                "open": 9.8,
                "high": 10.2,
                "low": 9.5,
                "close": 10.1,
            },
            (5, "600000.SH"): {
                "open": 9.6,
                "high": 9.7,
                "low": 9.4,
                "close": 9.5,
            },
        }
    )
    result = _run(
        scores=_scores(switch_at=20),
        bars=bars,
        exit_rules=ExitRules(
            stop_loss_mode="candle_low",
            stop_lookback=10,
            take_profit_r=2.0,
        ),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "stop_loss"
    # 买入前最近阳线（D0）低点 9.5 作为止损价，跳空低开按止损价成交
    assert sells[0]["price"] == pytest.approx(9.5)
    assert result.to_dict()["exit_rules"]["stop_loss_mode"] == "candle_low"


def test_structural_stop_take_profit_uses_r_multiple() -> None:
    bars = _bars(
        {
            (0, "600000.SH"): {
                "open": 9.8,
                "high": 10.2,
                "low": 9.5,
                "close": 10.1,
            },
            (5, "600000.SH"): {
                "open": 10.4,
                "high": 11.2,
                "low": 10.3,
                "close": 11.0,
            },
        }
    )
    result = _run(
        scores=_scores(switch_at=20),
        bars=bars,
        exit_rules=ExitRules(stop_loss_mode="candle_low", take_profit_r=2.0),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "take_profit"
    # 成本 10.0，结构止损 9.5（0.5R），2R 止盈 11.0
    assert sells[0]["price"] == pytest.approx(11.0)


def test_structural_stop_falls_back_to_pct_without_bullish_candle() -> None:
    bars = _bars(
        {
            # Keep the stop fill above the daily lower limit.
            (9, "600000.SH"): {"low": 9.6, "close": 9.6},
            (10, "600000.SH"): {
                "open": 9.5,
                "high": 9.6,
                "low": 8.8,
                "close": 9.2,
            },
        }
    )
    result = _run(
        scores=_scores(switch_at=11),
        bars=bars,
        exit_rules=ExitRules(
            stop_loss_mode="candle_low",
            stop_loss=0.10,
            take_profit_r=1.0,
        ),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "stop_loss"
    assert sells[0]["price"] == pytest.approx(9.0)


# ---- 最长持有 / 冷却期 ----
def test_max_holding_days_exits_on_schedule() -> None:
    result = _run(
        scores=_scores(switch_at=6),
        bars=_bars(),
        exit_rules=ExitRules(max_holding_days=5),
    )

    sells = _trades(result, "sell")
    assert sells
    assert sells[0]["exit_reason"] == "max_holding"
    # D1 开盘买入，持有 5 个交易日后于 D7 开盘退出
    assert sells[0]["trade_date"] == _date(6).isoformat()
    assert sells[0]["price"] == pytest.approx(10.0)


def test_cooldown_blocks_reentry_after_stop_loss() -> None:
    bars = _bars(
        {
            # Keep the stop fill above the daily lower limit.
            (9, "600000.SH"): {"low": 9.6, "close": 9.6},
            (10, "600000.SH"): {
                "open": 9.5,
                "high": 9.6,
                "low": 8.8,
                "close": 9.2,
            },
        }
    )
    result = _run(
        scores=_scores(),
        bars=bars,
        exit_rules=ExitRules(stop_loss=0.10, cooldown_days=5),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    buys = _trades(result, "buy")
    buy_dates = [trade["trade_date"] for trade in buys]
    # 止损日 D10 起冷却：D11–D15 不得回补，D16 重新买入
    assert buy_dates == [_date(1).isoformat(), _date(16).isoformat()]


# ---- 个股盈亏统计 ----


def _symbol_stats(result) -> dict[str, dict]:
    return {item["symbol"]: item for item in result.to_dict()["symbol_stats"]}


def test_symbol_stats_match_sell_trades_and_holding_days() -> None:
    bars = _bars(
        {
            # Keep the stop fill above the daily lower limit.
            (9, "600000.SH"): {"low": 9.6, "close": 9.6},
            (10, "600000.SH"): {
                "open": 9.5,
                "high": 9.6,
                "low": 8.8,
                "close": 9.2,
            },
        }
    )
    result = _run(
        scores=_scores(),
        bars=bars,
        exit_rules=ExitRules(stop_loss=0.10, cooldown_days=120),
    )

    sell = _trades(result, "sell")[0]
    assert sell["cost"] == pytest.approx(10.0)
    assert sell["holding_days"] == 9  # D1 开盘买入，D10 止损卖出
    entry = _symbol_stats(result)["600000.SH"]
    assert entry["trades"] == 2
    assert entry["buys"] == 1
    assert entry["sells"] == 1
    assert entry["realized_pnl"] == pytest.approx(sell["pnl"], abs=0.01)
    assert entry["realized_pnl"] < 0
    assert entry["win_rate"] == 0.0
    assert entry["avg_holding_days"] == 9
    assert entry["open_quantity"] == 0
    assert entry["return_pct"] == pytest.approx(
        entry["realized_pnl"] / entry["buy_amount"], rel=1e-6
    )


def test_symbol_stats_take_profit_marks_win() -> None:
    bars = _bars(
        {
            (10, "600000.SH"): {
                "open": 10.6,
                "high": 11.3,
                "low": 10.5,
                "close": 10.8,
            },
        }
    )
    result = _run(
        scores=_scores(),
        bars=bars,
        exit_rules=ExitRules(stop_loss=0.10, take_profit_r=1.0),
    )

    entry = _symbol_stats(result)["600000.SH"]
    assert entry["realized_pnl"] > 0
    assert entry["win_rate"] == 1.0
    assert entry["profit_loss_ratio"] is None


def test_symbol_stats_track_held_drawdown_and_open_position() -> None:
    bars = _bars(
        {
            (5, "600000.SH"): {
                "open": 10.0,
                "high": 10.2,
                "low": 8.9,
                "close": 9.0,
            },
        }
    )
    result = _run(scores=_scores(), bars=bars, exit_rules=ExitRules(stop_loss=0.5))

    entry = _symbol_stats(result)["600000.SH"]
    assert entry["sells"] == 0
    assert entry["realized_pnl"] == 0
    assert entry["open_quantity"] > 0
    assert entry["open_pnl"] == pytest.approx(0.0, abs=0.01)
    assert entry["max_drawdown_pct"] == pytest.approx(-0.10, abs=0.011)


def test_next_open_trade_ignores_later_prices_volume_and_scores():
    baseline = _run(scores=_scores(), bars=_bars())
    changed = _bars({(1, SYMBOLS[0]): {"close": 11, "high": 11, "volume": 10}})
    perturbed = _run(scores=_scores(switch_at=2), bars=changed)
    first = _trades(baseline, "buy")[0]
    assert first["symbol"] == SYMBOLS[0]
    assert _trades(perturbed, "buy")[0] == first
