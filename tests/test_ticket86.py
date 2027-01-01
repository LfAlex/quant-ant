"""票 86：退出委员会（ma_break/box_break、ratchet、climax、分层仲裁、时间止损）。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.strategy.config import ExitRules, StrategyConfig, validate_strategy_config
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.factory import FACTORY_CONFIGS, factory_configs

DATES = pd.bdate_range("2024-01-02", periods=30)
SYMBOLS = ["600000.SH", "600001.SH", "600002.SH"]


def _date(index: int) -> date:
    return DATES[index].date()


def _config(exit_rules: ExitRules) -> StrategyConfig:
    payload = {
        "name": "退出委员会测试",
        "factors": [{"name": "test_score", "weight": 1.0}],
        "selection": {"top_n": 1, "weighting": "equal"},
        "exit_rules": exit_rules.model_dump(),
        "backtest": {
            "start": _date(0).isoformat(),
            "end": _date(len(DATES) - 1).isoformat(),
        },
    }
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


def _scores(signal_index: int | None = None) -> pd.DataFrame:
    if signal_index is None:
        return pd.DataFrame({"600000.SH": 1.0, "600001.SH": 0.9, "600002.SH": 0.5}, index=DATES)
    panel = pd.DataFrame(index=DATES, columns=SYMBOLS, dtype=float)
    panel.loc[DATES[signal_index], "600000.SH"] = 1.0
    return panel


def _run(
    bars: pd.DataFrame,
    exit_rules: ExitRules,
    *,
    signal_index: int | None = None,
):
    strategy = ConfigurableStrategy(
        _config(exit_rules),
        factor_panels={"test_score": _scores(signal_index)},
        meta=_meta(),
    )
    settings = StrategyRunSettings(
        start=_date(0),
        end=_date(len(DATES) - 1),
        slippage=0.0,
        impact_coef=0.0,
        max_impact=0.0,
    )
    return run_strategy_backtest(
        strategy, bars, pd.Series(3000.0, index=DATES), settings, rebalance="daily"
    )


def _sells(result) -> list[dict]:
    return [trade for trade in result.trades if trade["side"] == "sell"]


# ---- 配置校验 ----


def test_exit_committee_config_defaults_and_validation() -> None:
    legacy = ExitRules(stop_loss=0.08)
    assert legacy.exit_stack is None
    assert legacy.time_stop_requires_below_1r is False
    assert legacy.climax_exit is False
    assert legacy.ma_break_window == 20
    assert legacy.box_lookback == 20

    rules = ExitRules(
        stop_loss_mode="ma_break",
        exit_stack=["ma_break", "box_break", "climax_exit"],
        climax_exit=True,
    )
    assert rules.stop_loss_mode == "ma_break"

    with pytest.raises(ValueError, match="重复"):
        ExitRules(stop_loss=0.08, exit_stack=["ma_break", "ma_break"])
    with pytest.raises(ValueError, match="climax_exit"):
        ExitRules(stop_loss=0.08, exit_stack=["climax_exit"])
    with pytest.raises(ValueError, match="R 基准"):
        ExitRules(stop_loss_mode="ma_break", take_profit_r=2.0)
    errors = validate_strategy_config(
        {
            "name": "x",
            "factors": [{"name": "test_score", "weight": 1.0}],
            "exit_rules": {
                "stop_loss_mode": "box_break",
                "exit_stack": ["box_break"],
            },
        },
        known_factors={"test_score"},
    )
    assert errors == []


# ---- 出厂预设 ----


def test_factory_trend_presets_drop_fixed_r_take_profit_and_use_ratchet() -> None:
    trend = [
        "Sequoia-Turtle",
        "Sequoia-MaVolume",
        "Sequoia-HighTightFlag",
        "Sequoia-LimitUpShakeout",
        "Sequoia-UptrendLimitDown",
        "Sequoia-RpsBreakout",
        "缠论三买",
        "缠论笔上攻",
        "S19均线趋势低吸",
        "S20箱体突破",
        "S21回踩确认",
        "S24年线突破",
        "S25缩量回踩",
        "S27缺口回踩",
        "S28多头排列初期",
        "S30三重滤网",
        "S10龙回头",
        "S15N字",
        "S35道氏确认",
        "RPS 动量突破",
    ]
    for name in trend:
        rules = FACTORY_CONFIGS[name]["exit_rules"]
        assert rules.get("take_profit_r") is None, name
        assert rules.get("trailing_take_profit") == "ratchet", name

    for name in ["S26超跌反弹", "S33背离反转", "S34箱体低吸", "缠论底背驰"]:
        assert FACTORY_CONFIGS[name]["exit_rules"].get("take_profit_r") is not None, name

    assert len(factory_configs()) == len(FACTORY_CONFIGS)


# ---- 旧配置回归 ----


def test_legacy_config_still_uses_single_mode_order_and_no_committee_events() -> None:
    bars = _bars(
        {
            (9, "600000.SH"): {"close": 9.9},
            (10, "600000.SH"): {"open": 9.5, "high": 9.6, "low": 8.92, "close": 9.2},
        }
    )
    result = _run(bars, ExitRules(stop_loss=0.10))

    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "stop_loss"
    assert sells[0]["price"] == pytest.approx(9.0)
    payload = result.to_dict()
    assert payload["events"] == []
    assert payload["exit_reasons"] == {"stop_loss": 1}


def test_stop_at_limit_down_cannot_fill() -> None:
    bars = _bars({(10, "600000.SH"): {"open": 9.5, "high": 9.6, "low": 9.0, "close": 9.2}})
    result = _run(bars, ExitRules(stop_loss=0.10))
    assert not _sells(result)
    assert result.blocked["limit"] == 1


# ---- ma_break ----


def test_ma_break_sells_next_open_after_close_confirmation() -> None:
    bars = _bars(
        {
            (9, "600000.SH"): {"open": 9.9, "high": 9.95, "low": 8.4, "close": 8.5},
            (10, "600000.SH"): {"open": 8.3, "high": 8.4, "low": 8.1, "close": 8.2},
        }
    )
    result = _run(
        bars,
        ExitRules(stop_loss_mode="ma_break", ma_break_window=5, ma_break_atr_beta=0.0),
    )

    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(10).isoformat()
    assert sells[0]["exit_reason"] == "ma_break"
    assert sells[0]["price"] == pytest.approx(8.3)


def test_ma_break_ignores_intraday_break_and_atr_buffer() -> None:
    bars = _bars(
        {
            # 盘中跌破但收盘仍在均线上：不触发
            (9, "600000.SH"): {"open": 9.9, "high": 10.1, "low": 8.9, "close": 10.0},
            # 收盘略低于均线但未跌破 MA-0.5×ATR：不触发
            (12, "600000.SH"): {"open": 9.95, "high": 10.0, "low": 9.85, "close": 9.9},
        }
    )
    result = _run(
        bars,
        ExitRules(
            stop_loss_mode="ma_break",
            ma_break_window=5,
            ma_break_atr_beta=0.5,
            atr_window=5,
        ),
    )

    assert _sells(result) == []


def test_ma_break_falls_back_to_pct_stop_when_window_not_ready() -> None:
    bars = _bars({(5, "600000.SH"): {"open": 9.7, "high": 9.8, "low": 9.3, "close": 9.4}})
    result = _run(
        bars,
        ExitRules(stop_loss_mode="ma_break", ma_break_window=20, stop_loss=0.05),
    )

    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "stop_loss"
    assert sells[0]["price"] == pytest.approx(9.5)


# ---- box_break ----


def test_box_break_sells_next_open_after_close_below_box_low() -> None:
    bars = _bars(
        {
            (9, "600000.SH"): {"open": 9.5, "high": 9.6, "low": 9.4, "close": 9.5},
            (10, "600000.SH"): {"open": 9.2, "high": 9.3, "low": 9.1, "close": 9.2},
        }
    )
    result = _run(
        bars,
        ExitRules(stop_loss_mode="box_break", box_lookback=5, box_break_atr_beta=0.0),
    )

    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(10).isoformat()
    assert sells[0]["exit_reason"] == "box_break"
    assert sells[0]["price"] == pytest.approx(9.2)


def test_box_break_ignores_intraday_break_without_close_confirmation() -> None:
    bars = _bars({(9, "600000.SH"): {"open": 9.9, "high": 10.0, "low": 9.0, "close": 9.95}})
    result = _run(
        bars,
        ExitRules(stop_loss_mode="box_break", box_lookback=5, box_break_atr_beta=0.0),
    )

    assert _sells(result) == []


# ---- climax_exit 真值表 ----


def _climax_rules() -> ExitRules:
    return ExitRules(
        stop_loss=0.50,
        exit_stack=["climax_exit"],
        climax_exit=True,
    )


def test_climax_exit_triggers_on_hot_volume_plus_stall() -> None:
    bars = _bars(
        {
            (9, "600000.SH"): {
                "open": 9.9,
                "high": 10.4,
                "low": 9.8,
                "close": 10.05,
                "volume": 20_000_000.0,
            },
            (10, "600000.SH"): {"open": 10.5, "high": 10.6, "low": 10.4, "close": 10.5},
        }
    )
    result = _run(bars, _climax_rules())

    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(10).isoformat()
    assert sells[0]["exit_reason"] == "climax_exit"
    assert sells[0]["price"] == pytest.approx(10.5)


def test_climax_exit_ignores_hot_volume_without_stall_or_divergence() -> None:
    bars = _bars(
        {
            (9, "600000.SH"): {
                "open": 10.0,
                "high": 10.3,
                "low": 9.9,
                "close": 10.2,
                "volume": 20_000_000.0,
            }
        }
    )
    result = _run(bars, _climax_rules())

    assert _sells(result) == []


def test_climax_exit_ignores_stall_without_hot_volume() -> None:
    bars = _bars(
        {
            (9, "600000.SH"): {
                "open": 9.9,
                "high": 10.4,
                "low": 9.8,
                "close": 10.05,
                "volume": 5_000_000.0,
            }
        }
    )
    result = _run(bars, _climax_rules())

    assert _sells(result) == []


# ---- ratchet 跟踪止盈 ----


def test_ratchet_moves_stop_to_cost_after_one_r() -> None:
    bars = _bars({(5, "600000.SH"): {"open": 10.4, "high": 11.2, "low": 10.2, "close": 11.0}})
    result = _run(bars, ExitRules(stop_loss=0.10, trailing_take_profit="ratchet"))

    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(6).isoformat()
    assert sells[0]["price"] == pytest.approx(10.0)


def test_ratchet_switches_to_chandelier_at_two_r_and_never_moves_down() -> None:
    bars = _bars(
        {
            (13, "600000.SH"): {"open": 11.0, "high": 13.0, "low": 11.0, "close": 12.9},
            (14, "600000.SH"): {"open": 12.5, "high": 12.8, "low": 12.2, "close": 12.6},
            (15, "600000.SH"): {"open": 12.0, "high": 12.2, "low": 11.9, "close": 12.0},
        }
    )
    result = _run(
        bars,
        ExitRules(
            stop_loss=0.10,
            trailing_take_profit="ratchet",
            trailing_atr_mult=1.0,
            atr_window=5,
        ),
    )

    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(15).isoformat()
    # 2R 后吊灯止损约 12.08；次日最高 12.8 不应把止损下移
    assert sells[0]["price"] == pytest.approx(12.0)


# ---- 同日多条件分层仲裁 ----


def test_same_day_triggers_are_arbitrated_once_and_all_reasons_logged() -> None:
    bars = _bars({(5, "600000.SH"): {"open": 10.5, "high": 11.5, "low": 8.5, "close": 9.3}})
    result = _run(
        bars,
        ExitRules(
            stop_loss=0.10,
            take_profit_r=1.0,
            max_holding_days=4,
            exit_stack=["ma_break"],
            cooldown_days=29,
        ),
    )

    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(5).isoformat()
    assert sells[0]["exit_reason"] == "take_profit"
    assert sells[0]["price"] == pytest.approx(11.0)

    events = [event for event in result.to_dict()["events"] if event["event"] == "exit_committee"]
    assert len(events) == 1
    assert events[0]["reason"] == "take_profit"
    assert events[0]["detail"] == '{"triggers": ["take_profit", "stop_loss", "max_holding"]}'


# ---- 时间止损 ----


def test_time_stop_skipped_when_one_r_already_reached() -> None:
    bars = _bars({(17, "600000.SH"): {"open": 10.2, "high": 11.0, "low": 10.1, "close": 10.8}})
    result = _run(
        bars,
        ExitRules(
            stop_loss_mode="atr",
            atr_stop_mult=2.0,
            max_holding_days=4,
            time_stop_requires_below_1r=True,
            cooldown_days=29,
        ),
        signal_index=14,
    )

    assert _sells(result) == []


def test_time_stop_triggers_when_below_one_r() -> None:
    result = _run(
        _bars(),
        ExitRules(
            stop_loss_mode="atr",
            atr_stop_mult=2.0,
            max_holding_days=4,
            time_stop_requires_below_1r=True,
            cooldown_days=29,
        ),
        signal_index=14,
    )

    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(19).isoformat()
    assert sells[0]["exit_reason"] == "max_holding"
