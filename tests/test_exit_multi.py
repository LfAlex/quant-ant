"""多条件止盈止损：逐条件连接符（或分组、组内与）。"""

from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.strategy.config import ExitRules, StrategyConfig
from quant.strategy.engine import ConfigurableStrategy

DATES = pd.bdate_range("2024-01-02", periods=30)
SYMBOLS = ["600000.SH", "600001.SH", "600002.SH"]


def _date(index: int) -> date:
    return DATES[index].date()


def _config(exit_rules: ExitRules) -> StrategyConfig:
    return StrategyConfig.model_validate(
        {
            "name": "多条件退出测试",
            "factors": [{"name": "test_score", "weight": 1.0}],
            "selection": {"top_n": 1, "weighting": "equal"},
            "exit_rules": exit_rules.model_dump(),
            "backtest": {
                "start": _date(0).isoformat(),
                "end": _date(len(DATES) - 1).isoformat(),
            },
        },
        context={"known_factors": {"test_score"}},
    )


def _bars(overrides: dict[tuple[int, str], dict[str, float]]) -> pd.DataFrame:
    rows = []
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


def _run(bars: pd.DataFrame, exit_rules: ExitRules):
    scores = pd.DataFrame({"600000.SH": 1.0, "600001.SH": 0.9, "600002.SH": 0.5}, index=DATES)
    strategy = ConfigurableStrategy(
        _config(exit_rules), factor_panels={"test_score": scores}, meta=_meta()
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


def _exit_events(result) -> list[dict]:
    events = []
    for event in result.to_dict()["events"]:
        if event["event"] == "exit_committee":
            events.append(json.loads(event["detail"]))
    return events


def test_multi_condition_validation() -> None:
    rules = ExitRules(
        stop_loss=0.10,
        stop_loss_conditions=[
            {"mode": "pct"},
            {"mode": "ma_break", "join": "or"},
        ],
        take_profit_conditions=[{"mode": "fixed_r", "join": "or"}],
        take_profit_r=2.0,
    )
    assert rules.effective_stop_modes() == ["pct", "ma_break"]
    assert rules.effective_take_profit_modes() == ["fixed_r"]
    # 首个条件没有上一条，连接符统一归一为 and
    assert rules.stop_loss_conditions[0].join == "and"
    assert rules.take_profit_conditions[0].join == "and"

    with pytest.raises(ValueError, match="重复"):
        ExitRules(
            stop_loss=0.10,
            stop_loss_conditions=[{"mode": "pct"}, {"mode": "pct", "join": "or"}],
        )
    # 整组可以清空（保存时再校验收敛），加载历史配置不受影响
    empty_rules = ExitRules(
        stop_loss_conditions=[],
        take_profit_conditions=[],
        max_holding_days=5,
    )
    assert empty_rules.effective_stop_modes() == []
    assert empty_rules.effective_take_profit_modes() == []
    with pytest.raises(ValueError, match="不能同时配置"):
        ExitRules(
            stop_loss=0.10,
            stop_loss_conditions=[{"mode": "pct"}],
            exit_stack=["ma_break"],
        )
    with pytest.raises(ValueError, match="fixed_r"):
        ExitRules(
            stop_loss=0.10,
            take_profit_conditions=[{"mode": "fixed_r"}],
        )
    with pytest.raises(ValueError, match="百分比止损"):
        ExitRules(stop_loss_conditions=[{"mode": "pct"}])


def test_any_connection_sells_when_one_stop_triggers() -> None:
    bars = _bars(
        {
            (9, "600000.SH"): {"open": 9.9, "high": 9.95, "low": 8.4, "close": 8.5},
            (10, "600000.SH"): {"open": 8.3, "high": 8.4, "low": 8.1, "close": 8.2},
        }
    )
    result = _run(
        bars,
        ExitRules(
            stop_loss=0.50,
            stop_loss_conditions=[
                {"mode": "pct"},
                {"mode": "ma_break", "join": "or"},
            ],
            ma_break_window=5,
            ma_break_atr_beta=0.0,
            cooldown_days=29,
        ),
    )
    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "ma_break"
    assert sells[0]["trade_date"] == _date(10).isoformat()


def test_all_connection_waits_until_every_stop_triggers_same_day() -> None:
    bars = _bars(
        {
            # 收盘跌破 MA：次日确认 ma_break
            (8, "600000.SH"): {"open": 10.0, "high": 10.1, "low": 9.7, "close": 9.5},
            # 盘中触及 pct 止损线 9.0：与 ma_break 同日生效
            (9, "600000.SH"): {"open": 8.9, "high": 9.0, "low": 8.8, "close": 8.85},
        }
    )
    result = _run(
        bars,
        ExitRules(
            stop_loss=0.10,
            stop_loss_conditions=[
                {"mode": "pct"},
                {"mode": "ma_break", "join": "and"},
            ],
            take_profit_conditions=[{"mode": "fixed_r"}],
            take_profit_r=2.0,
            ma_break_window=5,
            ma_break_atr_beta=0.0,
            cooldown_days=29,
        ),
    )
    sells = _sells(result)
    # 止损条目全部触发即可离场，不要求止盈条件也触发
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(9).isoformat()
    assert sells[0]["exit_reason"] == "stop_loss"
    events = _exit_events(result)
    assert events
    assert events[0]["joins"]["stop"] == ["and", "and"]
    assert "ma_break" in events[0]["triggers"] and "stop_loss" in events[0]["triggers"]


def test_all_connection_can_hold_without_every_condition() -> None:
    bars = _bars(
        {
            (9, "600000.SH"): {"open": 9.9, "high": 9.95, "low": 8.4, "close": 8.5},
            (10, "600000.SH"): {"open": 8.3, "high": 8.4, "low": 8.1, "close": 8.2},
        }
    )
    result = _run(
        bars,
        ExitRules(
            stop_loss=0.50,
            stop_loss_conditions=[
                {"mode": "pct"},
                {"mode": "ma_break", "join": "and"},
            ],
            ma_break_window=5,
            ma_break_atr_beta=0.0,
            cooldown_days=29,
        ),
    )
    assert _sells(result) == []


def test_or_starts_new_group_while_and_requires_both() -> None:
    base_bars = {
        (4, "600000.SH"): {"low": 9.0},
        (8, "600000.SH"): {"open": 10.0, "high": 10.0, "low": 9.4, "close": 9.5},
        (9, "600000.SH"): {"open": 9.4, "high": 9.45, "low": 9.3, "close": 9.35},
    }
    # pct(5%) 或 [ma_break 与 box_break]：只有 pct 触发也离场
    pct_only = _run(
        _bars(
            {
                (8, "600000.SH"): {"open": 10.0, "high": 10.1, "low": 9.7, "close": 10.0},
                (9, "600000.SH"): {"open": 9.6, "high": 9.65, "low": 9.4, "close": 9.45},
            }
        ),
        ExitRules(
            stop_loss=0.05,
            stop_loss_conditions=[
                {"mode": "pct"},
                {"mode": "ma_break", "join": "or"},
                {"mode": "box_break", "join": "and"},
            ],
            ma_break_window=5,
            ma_break_atr_beta=0.0,
            box_lookback=5,
            box_break_atr_beta=0.0,
            cooldown_days=29,
        ),
    )
    sells = _sells(pct_only)
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "stop_loss"

    # 只有 ma_break 触发、box_break 未触发：与组不成立，pct 也未触及
    ma_only = _run(
        _bars(base_bars),
        ExitRules(
            stop_loss=0.50,
            stop_loss_conditions=[
                {"mode": "pct"},
                {"mode": "ma_break", "join": "or"},
                {"mode": "box_break", "join": "and"},
            ],
            ma_break_window=5,
            ma_break_atr_beta=0.0,
            box_lookback=5,
            box_break_atr_beta=0.0,
            cooldown_days=29,
        ),
    )
    assert _sells(ma_only) == []

    # ma_break 与 box_break 同日确认：与组成立（箱体下沿仍为默认 9.8）
    both = _run(
        _bars(
            {
                (8, "600000.SH"): {"open": 10.0, "high": 10.0, "low": 9.4, "close": 9.5},
                (9, "600000.SH"): {"open": 9.4, "high": 9.45, "low": 9.3, "close": 9.35},
            }
        ),
        ExitRules(
            stop_loss=0.50,
            stop_loss_conditions=[
                {"mode": "pct"},
                {"mode": "ma_break", "join": "or"},
                {"mode": "box_break", "join": "and"},
            ],
            ma_break_window=5,
            ma_break_atr_beta=0.0,
            box_lookback=5,
            box_break_atr_beta=0.0,
            cooldown_days=29,
        ),
    )
    both_sells = _sells(both)
    assert len(both_sells) == 1
    assert both_sells[0]["exit_reason"] == "ma_break"
    assert both_sells[0]["trade_date"] == _date(9).isoformat()


def test_time_stop_remains_independent_under_all_connection() -> None:
    result = _run(
        _bars({}),
        ExitRules(
            stop_loss=0.10,
            stop_loss_conditions=[
                {"mode": "pct"},
                {"mode": "ma_break", "join": "and"},
            ],
            ma_break_window=20,
            ma_break_atr_beta=0.0,
            max_holding_days=5,
            cooldown_days=29,
        ),
    )
    sells = _sells(result)
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "max_holding"


def test_take_profit_or_and_connection() -> None:
    bars = _bars(
        {
            (5, "600000.SH"): {"open": 10.2, "high": 11.2, "low": 10.0, "close": 11.0},
            (6, "600000.SH"): {"open": 10.5, "high": 11.2, "low": 9.9, "close": 10.2},
        }
    )
    base = dict(
        stop_loss=0.10,
        stop_loss_conditions=[{"mode": "pct"}],
        take_profit_r=1.0,
        trailing_take_profit="breakeven",
        cooldown_days=29,
    )
    any_result = _run(
        bars,
        ExitRules(
            **base,
            take_profit_conditions=[
                {"mode": "fixed_r"},
                {"mode": "trailing", "join": "or"},
            ],
        ),
    )
    any_sells = _sells(any_result)
    assert len(any_sells) == 1
    assert any_sells[0]["trade_date"] == _date(5).isoformat()
    assert any_sells[0]["exit_reason"] == "take_profit"

    all_result = _run(
        bars,
        ExitRules(
            **base,
            take_profit_conditions=[
                {"mode": "fixed_r"},
                {"mode": "trailing", "join": "and"},
            ],
        ),
    )
    all_sells = _sells(all_result)
    assert len(all_sells) == 1
    assert all_sells[0]["trade_date"] == _date(6).isoformat()
    assert all_sells[0]["exit_reason"] == "take_profit"
    events = _exit_events(all_result)
    assert events
    assert events[0]["joins"]["take_profit"] == ["and", "and"]
    assert "trailing_stop" in events[0]["triggers"]


def test_save_time_requires_one_stop_and_one_take_profit() -> None:
    from quant.api.app import _exit_rule_value_errors

    empty = ExitRules(
        stop_loss_conditions=[],
        take_profit_conditions=[],
        max_holding_days=5,
    )
    assert _exit_rule_value_errors({"exit_rules": empty.model_dump()}) == [
        "启用退出规则时至少需要保留一个止损条件",
        "启用退出规则时至少需要保留一个止盈条件",
    ]
    complete = ExitRules(
        stop_loss=0.10,
        stop_loss_conditions=[{"mode": "pct"}],
        take_profit_conditions=[{"mode": "climax_exit"}],
        climax_exit=True,
    )
    assert _exit_rule_value_errors({"exit_rules": complete.model_dump()}) == []
