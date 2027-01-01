"""票 81：ATR/结构止损、跟踪止盈、d_max 准入、事件留痕、仲裁、风险反算与滑点三档。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.strategy.arbitration import CandidateSignal, arbitrate_signals
from quant.strategy.config import ExitRules, StrategyConfig, validate_strategy_config
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.sizing import (
    atr_stop,
    golden_sample_s01,
    risk_per_trade_shares,
    structure_stop,
)
from quant.strategy.slippage import DEFAULT_SLIPPAGE_TIERS, build_slippage_report

DATES = pd.bdate_range("2024-01-02", periods=30)
SYMBOLS = ["600000.SH", "600001.SH", "600002.SH"]


def _date(index: int) -> date:
    return DATES[index].date()


def _config(*, top_n: int = 1, exit_rules: ExitRules | None = None) -> StrategyConfig:
    payload = {
        "name": "退出升级测试",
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


def _scores() -> pd.DataFrame:
    return pd.DataFrame({"600000.SH": 1.0, "600001.SH": 0.9, "600002.SH": 0.5}, index=DATES)


def test_rollout_review_runs_both_versions(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from quant.backtest.market_rules import default_rule_book
    from quant.research_ai import rollout_review as review

    config = _config().to_dict()
    panels = {"test_score": _scores()}
    inputs = panels, _meta(), _bars(), pd.Series(3000.0, index=DATES)
    monkeypatch.setattr(review, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    monkeypatch.setattr(
        review,
        "DefaultBackend",
        lambda *a: SimpleNamespace(backtest_inputs=lambda *args, **kw: inputs),
    )
    monkeypatch.setattr(review, "load_rule_book", lambda conn: default_rule_book())
    monkeypatch.setattr(review, "read_panel", lambda *a, **kw: _scores())
    result = review.review(None, config, {"test_score": 1}, "test_score", 2)
    assert result["baseline"] == result["candidate"]
    assert result["reason"] == "ROLLOUT_NO_IMPROVEMENT"


def test_shadow_position_matching():
    from quant.research_ai.rl.environment import MatchingEnvironment

    env = MatchingEnvironment(
        _config(), {"test_score": _scores()}, _meta(), _bars(), pd.Series(3000.0, index=DATES)
    )
    assert env(pd.Series(0.1, index=DATES)) < 0
    with pytest.raises(ValueError, match="超限"):
        env(pd.Series(1.2, index=DATES))
    with pytest.raises(ValueError, match="不一致"):
        env(pd.Series(0.1, index=DATES.delete(5)))


def _late_scores(signal_index: int = 14) -> pd.DataFrame:
    """只在指定日给 A 有效分数，确保回测在该日之后才建仓。"""
    panel = pd.DataFrame(index=DATES, columns=SYMBOLS, dtype=float)
    panel.loc[DATES[signal_index], "600000.SH"] = 1.0
    return panel


def _run(
    *,
    scores: pd.DataFrame,
    bars: pd.DataFrame,
    exit_rules: ExitRules | None = None,
    top_n: int = 1,
    slippage: float = 0.0,
):
    config = _config(top_n=top_n, exit_rules=exit_rules)
    strategy = ConfigurableStrategy(config, factor_panels={"test_score": scores}, meta=_meta())
    settings = StrategyRunSettings(
        start=_date(0),
        end=_date(len(DATES) - 1),
        slippage=slippage,
        impact_coef=0.0,
        max_impact=0.0,
    )
    benchmark = pd.Series(3000.0, index=DATES)
    return run_strategy_backtest(strategy, bars, benchmark, settings, rebalance="daily")


def _trades(result, side: str) -> list[dict]:
    return [trade for trade in result.trades if trade["side"] == side]


# ---- 配置校验与向后兼容 ----


def test_exit_rules_new_modes_and_defaults_are_backward_compatible() -> None:
    atr = ExitRules(stop_loss_mode="atr", take_profit_r=2.0)
    assert atr.atr_stop_mult == 2.0
    assert atr.atr_window == 14
    structure = ExitRules(stop_loss_mode="structure")
    assert structure.structure_lookback == 20
    assert structure.structure_stop_beta == 0.4

    legacy = ExitRules(stop_loss=0.1)
    payload = legacy.model_dump()
    assert payload["stop_loss_mode"] == "pct"
    assert payload["trailing_take_profit"] == "none"
    assert payload["d_max"] is None


def test_exit_rules_reject_invalid_new_combinations() -> None:
    with pytest.raises(ValueError, match="breakeven"):
        ExitRules(trailing_take_profit="breakeven", max_holding_days=5)
    with pytest.raises(ValueError):
        ExitRules(stop_loss=0.1, d_max=0.6)
    with pytest.raises(ValueError):
        ExitRules(stop_loss=0.1, trailing_take_profit="chandelier")  # type: ignore[arg-type]
    errors = validate_strategy_config(
        {
            "name": "x",
            "factors": [{"name": "test_score", "weight": 1.0}],
            "exit_rules": {"stop_loss_mode": "atr", "take_profit_r": 2.0},
        },
        known_factors={"test_score"},
    )
    assert errors == []


# ---- 旧配置回归 ----


def test_legacy_pct_stop_result_unchanged() -> None:
    bars = _bars(
        {
            (9, "600000.SH"): {"close": 9.9},
            (10, "600000.SH"): {"open": 9.5, "high": 9.6, "low": 8.92, "close": 9.2},
        }
    )
    result = _run(scores=_scores(), bars=bars, exit_rules=ExitRules(stop_loss=0.10))

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "stop_loss"
    assert sells[0]["price"] == pytest.approx(9.0)
    payload = result.to_dict()
    assert payload["exit_reasons"] == {"stop_loss": 1}
    assert payload["events"] == []
    assert payload["event_counts"] == {}


# ---- ATR / 结构止损 ----


def test_atr_stop_uses_entry_minus_multiple_of_atr() -> None:
    bars = _bars({(16, "600000.SH"): {"open": 9.5, "high": 9.6, "low": 8.8, "close": 9.2}})
    result = _run(
        scores=_late_scores(),
        bars=bars,
        exit_rules=ExitRules(stop_loss_mode="atr", atr_stop_mult=2.0),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(16).isoformat()
    # 前 14 日 ATR=0.4，入场 10.0 → 止损 10.0-2×0.4=9.2；开盘 9.5 低于止损，按 9.2 成交
    assert sells[0]["price"] == pytest.approx(9.2)


def test_structure_stop_takes_lower_swing_low_and_subtracts_beta_atr() -> None:
    bars = _bars(
        {
            (5, "600000.SH"): {"open": 9.8, "high": 10.2, "low": 9.0, "close": 9.9},
            (15, "600000.SH"): {"low": 9.7, "close": 9.7},
            (16, "600000.SH"): {"open": 9.5, "high": 9.6, "low": 8.75, "close": 9.2},
        }
    )
    result = _run(
        scores=_late_scores(),
        bars=bars,
        exit_rules=ExitRules(
            stop_loss_mode="structure",
            structure_lookback=20,
            structure_stop_beta=0.4,
        ),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["exit_reason"] == "stop_loss"
    # 摆动低点 9.0，ATR≈0.457 → 止损 9.0-0.4×0.457=8.82
    assert sells[0]["price"] == pytest.approx(8.82, abs=0.01)


# ---- 跟踪止盈 ----


def test_breakeven_trailing_moves_stop_to_cost_after_one_r() -> None:
    bars = _bars({(5, "600000.SH"): {"open": 10.4, "high": 11.2, "low": 10.2, "close": 11.0}})
    result = _run(
        scores=_scores(),
        bars=bars,
        exit_rules=ExitRules(stop_loss=0.10, trailing_take_profit="breakeven"),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(6).isoformat()
    assert sells[0]["price"] == pytest.approx(10.0)


def test_atr_trailing_ratchets_stop_above_cost() -> None:
    bars = _bars(
        {
            (13, "600000.SH"): {"open": 11.7, "high": 12.0, "low": 11.6, "close": 11.9},
            (14, "600000.SH"): {"open": 10.8, "high": 11.02, "low": 10.3, "close": 10.8},
        }
    )
    result = _run(
        scores=_scores(),
        bars=bars,
        exit_rules=ExitRules(
            stop_loss=0.10,
            trailing_take_profit="atr",
            trailing_atr_mult=2.0,
        ),
    )

    sells = _trades(result, "sell")
    assert len(sells) == 1
    assert sells[0]["trade_date"] == _date(14).isoformat()
    assert sells[0]["price"] == pytest.approx(10.8)


# ---- d_max 准入与事件 ----


def test_d_max_filters_signal_without_resizing_position() -> None:
    result = _run(
        scores=_late_scores(),
        bars=_bars(),
        exit_rules=ExitRules(stop_loss=0.10, d_max=0.03),
    )

    assert _trades(result, "buy") == []
    payload = result.to_dict()
    suppressed = [event for event in payload["events"] if event["event"] == "suppressed"]
    assert suppressed and suppressed[0]["reason"] == "d_max"
    assert payload["event_counts"]["suppressed:d_max"] == 1


def test_data_gap_event_when_exit_check_has_no_bar() -> None:
    bars = _bars()
    bars = bars[~((bars["trade_date"] == DATES[10]) & (bars["symbol"] == "600000.SH"))]
    result = _run(scores=_scores(), bars=bars, exit_rules=ExitRules(stop_loss=0.5))

    gaps = [event for event in result.to_dict()["events"] if event["event"] == "data_gap"]
    assert gaps and gaps[0]["reason"] == "missing_bar"


def test_rolled_over_event_when_exit_order_not_filled() -> None:
    bars = _bars(
        {
            (6, "600000.SH"): {
                "open": 10.0,
                "high": 10.2,
                "low": 9.8,
                "close": 10.0,
                "volume": 0.0,
            }
        }
    )
    result = _run(scores=_scores(), bars=bars, exit_rules=ExitRules(max_holding_days=5))

    sells = _trades(result, "sell")
    assert sells[0]["trade_date"] == _date(8).isoformat()
    rolled = [event for event in result.to_dict()["events"] if event["event"] == "rolled_over"]
    assert [event["reason"] for event in rolled] == ["unfilled_exit", "unfilled_exit"]


# ---- 多策略仲裁 ----


def test_arbitration_keeps_highest_score_per_symbol_and_day() -> None:
    day = date(2026, 1, 5)
    candidates = [
        CandidateSignal("S33", "600000.SH", day, score=0.8, priority=9),
        CandidateSignal("S20", "600000.SH", day, score=0.9, priority=1),
        CandidateSignal("S30", "600001.SH", day, score=0.7),
    ]

    result = arbitrate_signals(candidates)

    selected = {(item.symbol, item.strategy) for item in result.selected}
    assert selected == {("600000.SH", "S20"), ("600001.SH", "S30")}
    suppressed = [item.to_dict() for item in result.suppressed]
    assert suppressed == [
        {
            "strategy": "S33",
            "symbol": "600000.SH",
            "trade_date": day.isoformat(),
            "score": 0.8,
            "priority": 9,
            "requested_risk": 0.0,
            "weight": 1.0,
            "event": "suppressed",
            "reason": "duplicate_signal",
            "winner": "S20",
        }
    ]
    assert result.counts == {"selected": 2, "duplicate_signal": 1}


def test_arbitration_tie_breaks_by_priority_then_risk_budget() -> None:
    day = date(2026, 1, 5)
    same_score = [
        CandidateSignal("low", "600000.SH", day, score=0.9, priority=1),
        CandidateSignal("high", "600000.SH", day, score=0.9, priority=5),
    ]
    assert [item.strategy for item in arbitrate_signals(same_score).selected] == ["high"]

    budgeted = [
        CandidateSignal("A", "600000.SH", day, score=0.9, requested_risk=0.02),
        CandidateSignal("B", "600001.SH", day, score=0.8, requested_risk=0.02),
    ]
    result = arbitrate_signals(budgeted, risk_budget=0.03)
    assert [item.strategy for item in result.selected] == ["A"]
    assert result.suppressed[0].reason == "risk_budget"


# ---- 风险反算（黄金样例） ----


def test_structure_stop_golden_value() -> None:
    assert structure_stop(18.60, 0.80, beta=0.4) == 18.28
    assert atr_stop(20.00, 0.80, mult=1.5) == 18.80


def test_golden_sample_s01_matches_manual() -> None:
    report = golden_sample_s01()

    assert report["stop_price"] == 18.28
    assert report["risk_per_share"] == 1.72
    sizing = report["sizing"]
    assert sizing["raw_shares"] == 2325
    assert sizing["lot_shares"] == 2300
    assert sizing["cap_shares"] == 2000
    assert sizing["final_shares"] == 2000
    assert sizing["position_pct"] == pytest.approx(0.20)
    anti = report["anti_example"]
    assert anti["raw_shares"] == 6666
    assert anti["raw_position_pct"] == pytest.approx(0.6666, abs=1e-4)


def test_risk_per_trade_rejects_stop_above_entry() -> None:
    with pytest.raises(ValueError, match="止损价"):
        risk_per_trade_shares(200_000, 20.0, 20.5)


# ---- 滑点三档报告 ----


def test_slippage_report_runs_three_tiers_on_real_backtest() -> None:
    rows = build_slippage_report(
        lambda rate: _run(
            scores=_scores(),
            bars=_bars(),
            exit_rules=ExitRules(stop_loss=0.50),
            slippage=rate,
        )
    )

    assert [row["tier"] for row in rows] == ["low", "mid", "high"]
    assert [row["slippage"] for row in rows] == [rate for _, rate in DEFAULT_SLIPPAGE_TIERS]
    assert all(row["final_nav"] is not None for row in rows)
    assert rows[0]["final_nav"] >= rows[-1]["final_nav"]
