"""票 21 测试：验证九条 + 三配置 M2 报告。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from psycopg.connection import Connection

from quant.backtest.store import record_backtest_run
from quant.backtest.validation import (
    DEFAULT_REGIMES,
    VALIDATION_KEYS,
    ConfigValidationReport,
    GateEvidence,
    Regime,
    StrategyVersionRef,
    ValidationData,
    ValidationSettings,
    _pbo_cscv,
    _quantile_spread,
    _rank_ic_series,
    _walk_forward_folds,
    anchor_gate_evidence,
    parity_gate_evidence,
    run_m2_validation,
    run_validation_nine,
    settings_from_config,
    verify_lineage_replay,
)
from quant.strategy.config import SavedStrategy, StrategyConfig
from quant.strategy.factory import factory_configs

FACTOR_NAMES = (
    "momentum_20",
    "roe_ttm",
    "margin_change_5d",
    "turnover_5d",
    "limit_up_status",
    "pe_ttm",
    "pb",
    "ma_cross",
    "rsi_14",
    "sector_strength",
    "leader_rank",
    "turnover_agg",
    "roe_stable_8q",
    "pe_pct_3y",
    "turnover_low",
    "limit_shakeout",
    "limit_down_reversal",
    "rps_breakout",
    "rps_120",
    "circ_mv",
    "sequoia_turtle_breakout",
    "sequoia_ma_volume",
    "sequoia_high_tight_flag",
    "sequoia_limit_up_shakeout",
    "sequoia_uptrend_limit_down",
    "sequoia_rps_breakout",
    "chan_third_buy",
    "chan_bottom_divergence",
    "chan_bi_direction",
    "chan_buy_point",
    "chan_sell_point",
    "chan_bottom_fractal",
    "chan_top_fractal",
    "chan_top_divergence",
    "chan_zhongshu_position",
    "s19_pullback_signal",
    "s21_retest_confirm",
    "s24_yearline_break",
    "s25_shrink_pullback",
    "s28_ma_expansion",
    "s20_box_breakout",
    "s34_box_reversion",
    "s38_turtle_20_10",
    "s26_oversold_rebound",
    "s27_gap_reclaim",
    "s30_triple_screen",
    "s33_divergence",
    "s10_second_wave",
    "s15_n_pattern",
    "s35_dow_confirm",
    "s37_chip_concentration",
)
MAIN_START = date(2021, 1, 1)
MAIN_END = date(2022, 3, 31)
M2_END = date(2021, 12, 31)


@dataclass
class _Market:
    data: ValidationData
    config: StrategyConfig
    settings: ValidationSettings
    m2_settings: ValidationSettings
    configs: list[StrategyConfig]
    versions: dict[str, StrategyVersionRef]
    anchor: GateEvidence
    parity: GateEvidence


def _make_config() -> StrategyConfig:
    return StrategyConfig.from_dict(
        {
            "name": "测试九条v1",
            "factors": [
                {"name": "momentum_20", "weight": 0.6, "pre": ["zscore"]},
                {"name": "rsi_14", "weight": 0.4, "pre": ["zscore"]},
            ],
            "filters": {},
            "selection": {"top_n": 5, "max_weight": 0.3, "weighting": "fixed"},
            "backtest": {"initial_cash": 1_000_000, "slippage": 0.001},
        }
    )


def _make_regimes() -> tuple[Regime, ...]:
    return (
        Regime("r1", "段一", date(2021, 1, 4), date(2021, 4, 30)),
        Regime("r2", "段二", date(2021, 5, 3), date(2021, 8, 31)),
        Regime("r3", "段三", date(2021, 9, 1), date(2021, 12, 31)),
    )


def _build_market() -> _Market:
    rng = np.random.default_rng(21)
    dates = pd.bdate_range(MAIN_START, MAIN_END)
    symbols = [f"6000{index:02d}.SH" for index in range(12)]
    n_days, n_symbols = len(dates), len(symbols)

    panels = {
        name: pd.DataFrame(rng.normal(size=(n_days, n_symbols)), index=dates, columns=symbols)
        for name in FACTOR_NAMES
    }
    signal = panels["momentum_20"]
    signal = signal.sub(signal.mean(axis=1), axis=0).div(signal.std(axis=1), axis=0)
    returns = 0.0004 + 0.0025 * signal.to_numpy() + rng.normal(0, 0.008, size=(n_days, n_symbols))
    close = pd.DataFrame(10 * np.exp(np.cumsum(returns, axis=0)), index=dates, columns=symbols)
    bars = pd.DataFrame(
        [
            {
                "trade_date": day,
                "symbol": symbol,
                "open": float(close.at[day, symbol]) * 0.999,
                "close": float(close.at[day, symbol]),
                "volume": 1_000_000.0,
            }
            for day in dates
            for symbol in symbols
        ]
    )
    meta = pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": [50.0 + 5 * index for index in range(n_symbols)] * n_days,
            "industry": ["科技" if index % 2 == 0 else "制造" for index in range(n_symbols)]
            * n_days,
            "roe": 0.15,
            "debt_ratio": 0.3,
        },
        index=pd.MultiIndex.from_product([dates, symbols], names=["trade_date", "symbol"]),
    )
    benchmark_returns = 0.0001 + 0.002 * np.sin(np.arange(n_days) / 9)
    crash = (dates >= "2021-07-01") & (dates <= "2021-09-15")
    benchmark_returns = benchmark_returns - crash * 0.012
    benchmark = pd.Series(
        3000 * np.exp(np.cumsum(benchmark_returns)), index=dates, name="benchmark"
    )
    data = ValidationData(
        factor_panels=panels,
        meta=meta,
        bars=bars,
        benchmark=benchmark,
    )
    settings = ValidationSettings(
        start=MAIN_START,
        end=MAIN_END,
        walk_forward_train_years=1,
        walk_forward_test_years=1,
        max_walk_forward_folds=1,
        plateau_offsets=(0.8, 1.2),
        cost_multipliers=(0.5, 1.5),
        random_labels=100,
        cscv_blocks=8,
        regimes=_make_regimes(),
    )
    m2_settings = ValidationSettings(
        start=MAIN_START,
        end=M2_END,
        walk_forward_train_years=1,
        walk_forward_test_years=1,
        plateau_offsets=(0.8, 1.2),
        cost_multipliers=(0.5, 1.5),
        capacity_caps=(0.05, 0.1, 0.3),
        random_labels=20,
        cscv_blocks=4,
        regimes=_make_regimes(),
    )
    configs = factory_configs()
    versions = {
        config.name: StrategyVersionRef(
            strategy_id=100 + index,
            version=1,
            config_hash=config.config_hash,
        )
        for index, config in enumerate(configs)
    }
    return _Market(
        data=data,
        config=_make_config(),
        settings=settings,
        m2_settings=m2_settings,
        configs=configs,
        versions=versions,
        anchor=GateEvidence(
            passed=True,
            summary="锚点相关性 0.9721（阈值 0.95）",
            metrics={"correlation": 0.9721, "threshold": 0.95},
        ),
        parity=GateEvidence(
            passed=True,
            summary="7 条信号对照，差异 0 条，四语义覆盖",
            metrics={"checks": 7, "differences": 0, "behaviors_covered": True},
        ),
    )


@pytest.fixture(scope="module")
def market() -> _Market:
    return _build_market()


@pytest.fixture(scope="module")
def report(market: _Market) -> ConfigValidationReport:
    return run_validation_nine(
        market.config,
        market.data,
        market.settings,
        version=StrategyVersionRef(strategy_id=7, version=3, config_hash=market.config.config_hash),
        anchor=market.anchor,
        parity=market.parity,
        replay_dates=[date(2021, 2, 1), date(2021, 6, 1), date(2021, 11, 1)],
    )


@pytest.fixture(scope="module")
def m2_report(market: _Market, tmp_path_factory: pytest.TempPathFactory):
    output_dir = tmp_path_factory.mktemp("m2")
    return run_m2_validation(
        market.configs,
        market.data,
        market.m2_settings,
        versions=market.versions,
        anchor=market.anchor,
        parity=market.parity,
        output_dir=output_dir,
        replay_dates=[date(2021, 2, 1), date(2021, 6, 1), date(2021, 11, 1)],
    )


# ---- 参数与基础设施 ----


def test_validation_keys_and_spec_defaults() -> None:
    assert set(VALIDATION_KEYS) == {
        "single_factor",
        "in_out_sample",
        "walk_forward",
        "parameter_plateau",
        "cost_sensitivity",
        "multiple_testing",
        "regime_split",
        "capacity",
        "stress",
    }
    settings = ValidationSettings(start=date(2021, 1, 1), end=date(2022, 1, 1))
    assert settings.capacity_caps == (0.01, 0.05, 0.1, 0.3)
    assert settings.cost_multipliers == (0.5, 1.0, 1.5)
    assert settings.plateau_offsets == (0.8, 1.0, 1.2)
    assert settings.random_labels == 100
    assert settings.stress_drawdown_limit == 1.2
    assert settings.stress_sharpe_floor == -0.5
    assert settings.walk_forward_train_years == 3
    assert settings.walk_forward_test_years == 1
    assert [regime.key for regime in DEFAULT_REGIMES] == ["2015", "2018", "2020"]


def test_validation_settings_reject_invalid_values() -> None:
    with pytest.raises(ValueError):
        ValidationSettings(start=date(2022, 1, 1), end=date(2021, 1, 1))
    with pytest.raises(ValueError):
        ValidationSettings(start=date(2021, 1, 1), end=date(2022, 1, 1), cscv_blocks=3)
    with pytest.raises(ValueError):
        ValidationSettings(start=date(2021, 1, 1), end=date(2022, 1, 1), stress_drawdown_limit=0)
    with pytest.raises(ValueError):
        ValidationSettings(start=date(2021, 1, 1), end=date(2022, 1, 1), rebalance="quarterly")


def test_oos_split_and_settings_from_config(market: _Market) -> None:
    full = ValidationSettings(start=date(2007, 1, 1), end=date(2025, 12, 31))
    assert full.resolved_oos_start == date(2020, 1, 1)

    short = ValidationSettings(start=date(2021, 1, 1), end=date(2022, 1, 1))
    assert short.resolved_oos_start == date(2021, 7, 2)

    explicit = ValidationSettings(
        start=date(2021, 1, 1),
        end=date(2022, 1, 1),
        oos_start=date(2021, 10, 1),
    )
    assert explicit.resolved_oos_start == date(2021, 10, 1)

    settings = settings_from_config(market.config, start=MAIN_START, end=MAIN_END, random_labels=10)
    assert settings.fee == market.config.backtest.fee
    assert settings.slippage == market.config.backtest.slippage
    assert settings.initial_cash == market.config.backtest.initial_cash
    assert settings.random_labels == 10


def test_walk_forward_folds_use_train3_test1() -> None:
    settings = ValidationSettings(
        start=date(2015, 1, 1),
        end=date(2020, 6, 30),
        walk_forward_train_years=3,
        walk_forward_test_years=1,
    )
    folds = _walk_forward_folds(settings)
    assert len(folds) == 3
    assert folds[0].train_start == date(2015, 1, 1)
    assert folds[0].train_end == date(2017, 12, 31)
    assert folds[0].test_start == date(2018, 1, 1)
    assert folds[0].test_end == date(2018, 12, 31)
    assert folds[-1].test_end == date(2020, 6, 30)
    for fold in folds:
        assert abs((fold.train_end - fold.train_start).days - 1095) <= 1
        assert fold.test_start == fold.train_end + timedelta(days=1)


# ---- 工具函数正确性 ----


def test_rank_ic_and_quantile_spread_detect_monotonic_signal() -> None:
    index = pd.DatetimeIndex(["2021-01-04", "2021-01-05", "2021-01-06"])
    columns = ["a", "b", "c", "d"]
    factor = pd.DataFrame([[1, 2, 3, 4]] * 3, index=index, columns=columns)
    forward = pd.DataFrame([[0.01, 0.02, 0.03, 0.04]] * 3, index=index, columns=columns)

    ic = _rank_ic_series(factor, forward)
    assert ic.notna().all()
    assert ic.to_list() == pytest.approx([1.0, 1.0, 1.0])
    assert _quantile_spread(factor, forward, quantiles=2) > 0

    reversed_ic = _rank_ic_series(factor, -forward)
    assert reversed_ic.to_list() == pytest.approx([-1.0, -1.0, -1.0])
    assert _quantile_spread(factor, -forward, quantiles=2) < 0


def test_pbo_cscv_stable_strategy_is_not_overfit() -> None:
    rng = np.random.default_rng(3)
    index = pd.bdate_range("2021-01-01", periods=240)
    stable = 0.002 + rng.normal(0, 1e-5, size=len(index))
    noise = rng.normal(0, 0.01, size=(len(index), 3))
    returns = pd.DataFrame(
        np.column_stack([stable, noise]),
        index=index,
        columns=["stable", "n1", "n2", "n3"],
    )
    result = _pbo_cscv(returns, 4)
    assert result is not None
    pbo, combinations_count = result
    assert pbo == 0.0
    assert combinations_count == len(list(combinations(range(4), 2)))


def test_gate_evidence_and_version_ref() -> None:
    saved = SavedStrategy(
        strategy_id=11,
        name="多因子综合v1",
        version=2,
        config_hash="abc123",
        created=True,
    )
    ref = StrategyVersionRef.from_saved(saved)
    assert ref.to_dict() == {
        "strategy_id": 11,
        "version": 2,
        "config_hash": "abc123",
    }

    evidence = GateEvidence(True, "ok", {"correlation": float("nan"), "n": 3})
    assert evidence.to_dict()["metrics"]["correlation"] is None

    anchor = anchor_gate_evidence(
        cast(
            Any,
            SimpleNamespace(
                passed=True,
                correlation=0.97,
                config=SimpleNamespace(
                    correlation_threshold=0.95,
                    start=date(2021, 1, 1),
                    end=date(2021, 12, 31),
                ),
                diagnostics=SimpleNamespace(primary_suspect=None),
            ),
        )
    )
    assert anchor.passed
    assert anchor.metrics["threshold"] == 0.95

    parity = parity_gate_evidence(
        cast(
            Any,
            SimpleNamespace(
                passed=True,
                required_behaviors_covered=True,
                checks=[object(), object()],
                differences=[],
                behavior_summary={"limit_up_buy": {"passed": True}},
                rqalpha_benchmark_configured=False,
            ),
        )
    )
    assert parity.passed
    assert parity.metrics["checks"] == 2
    assert parity.metrics["rqalpha_benchmark_configured"] is False


def test_store_records_backtest_run_with_version() -> None:
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    cursor.fetchone.return_value = (42,)

    run_id = record_backtest_run(
        conn,
        strategy_id=7,
        params={"kind": "validation_nine", "start": MAIN_START},
        metrics={"sharpe": float("nan"), "return": 0.12},
        result_path="/tmp/report.json",
    )
    assert run_id == 42
    sql, params = cursor.execute.call_args.args
    assert "INSERT INTO backtest_run" in sql
    assert params[0] == 7
    assert params[2] == "done"
    assert params[3] == "/tmp/report.json"
    stored_metrics = json.loads(params[4])
    assert stored_metrics["sharpe"] is None
    assert stored_metrics["return"] == 0.12


# ---- 九条结构化结论 ----


def test_nine_checks_output_structured_conclusions(
    report: ConfigValidationReport, market: _Market
) -> None:
    assert set(report.checks) == set(VALIDATION_KEYS)
    assert report.nine_complete
    for check in report.checks.values():
        assert check.status in {"pass", "warn", "fail"}
        assert check.summary

    single = report.checks["single_factor"]
    assert single.status == "pass"
    assert single.metrics["computed"] == 2
    for factor in market.config.factor_names:
        detail = single.details[factor]
        assert detail["n_periods"] > 0
        assert set(detail["decay_ic"]) == {"1", "5", "20"}
        assert isinstance(detail["top_bottom_spread"], float)

    split = report.checks["in_out_sample"]
    assert split.metrics["split"] == market.settings.resolved_oos_start
    assert "in_sample" in split.metrics and "out_sample" in split.metrics

    walk = report.checks["walk_forward"]
    assert walk.metrics["folds_completed"] >= 1
    assert len(walk.metrics["chosen_top_n"]) == walk.metrics["folds_completed"]
    assert walk.details["folds"][0]["test_range"][0]

    plateau = report.checks["parameter_plateau"]
    assert plateau.metrics["variants"] >= 2
    assert len(plateau.details["variants"]) == plateau.metrics["variants"]
    assert {variant["max_weight"] for variant in plateau.details["variants"]} >= {0.24, 0.36}

    cost = report.checks["cost_sensitivity"]
    assert set(cost.metrics["runs"]) == {"0.5x", "1.5x"}
    assert isinstance(cost.metrics["degradation"], float)

    multiple = report.checks["multiple_testing"]
    assert multiple.metrics["n_random_labels"] == 100
    assert 0.0 <= multiple.metrics["dsr"] <= 1.0
    assert multiple.metrics["p_value"] is not None
    assert multiple.metrics["cscv_combinations"] > 0

    regime = report.checks["regime_split"]
    assert regime.metrics["segments"] == 3
    assert set(regime.details) == {"r1", "r2", "r3"}

    capacity = report.checks["capacity"]
    assert capacity.metrics["caps"] == 4
    assert set(capacity.details) == {"0.01", "0.05", "0.1", "0.3"}
    assert capacity.metrics["lowest_cap_fills"] >= 0

    stress = report.checks["stress"]
    assert stress.metrics["drawdown_limit"] == 1.2
    assert stress.metrics["sharpe_floor"] == -0.5
    assert isinstance(stress.metrics["drawdown_pass"], bool)
    assert isinstance(stress.metrics["sharpe_pass"], bool)


def test_report_gates_replay_and_m2_checks(report: ConfigValidationReport) -> None:
    assert set(report.gates) == {"anchor", "parity"}
    assert report.gates["anchor"].passed
    assert report.gates["parity"].passed

    assert report.replay["passed"]
    assert len(report.replay["dates"]) == 3
    assert report.replay["config_hash"] == report.config.config_hash
    assert report.replay["config_hash_roundtrip"] == report.config.config_hash
    assert all(item["passed"] for item in report.replay["dates"])

    checks = {check.key: check for check in report.m2_checks()}
    assert set(checks) == {
        "nine_checks",
        "anchor",
        "parity",
        "lineage",
        "config_version",
        "report_persisted",
    }
    assert checks["nine_checks"].passed
    assert checks["anchor"].passed
    assert checks["parity"].passed
    assert checks["lineage"].passed
    assert checks["config_version"].passed


def test_lineage_replay_is_deterministic(market: _Market) -> None:
    replay = verify_lineage_replay(
        market.config,
        market.data,
        replay_dates=[date(2021, 2, 1), date(2021, 6, 1), date(2021, 11, 1)],
    )
    assert replay["passed"]
    assert [item["trade_date"] for item in replay["dates"]] == [
        date(2021, 2, 1),
        date(2021, 6, 1),
        date(2021, 11, 1),
    ]
    for item in replay["dates"]:
        assert item["signal_hash"] == item["rerun_hash"]
        assert item["n_signals"] > 0

    missing = verify_lineage_replay(market.config, market.data, replay_dates=[date(2030, 1, 2)])
    assert missing["passed"] is False


# ---- 报告落盘与三配置 M2 ----


def test_report_persists_strict_json(report: ConfigValidationReport, tmp_path: Path) -> None:
    payload = report.to_dict()
    assert payload["strategy"]["version"]["strategy_id"] == 7
    assert "NaN" not in report.to_json()

    path = report.save(tmp_path / "validation.json")
    assert path.exists()
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["strategy"]["config_hash"] == report.config.config_hash
    assert loaded["strategy"]["version"]["version"] == 3
    assert set(loaded["checks"]) == set(VALIDATION_KEYS)
    assert loaded["gates"]["anchor"]["passed"] is True
    assert loaded["report_path"] == str(path)
    persisted = {item["key"]: item for item in loaded["m2_checks"]}
    assert persisted["report_persisted"]["passed"] is True


def test_m2_report_three_configs_all_green(
    m2_report: Any,
    market: _Market,
    tmp_path: Path,
) -> None:
    assert m2_report.passed
    assert len(m2_report.reports) == len(market.configs)
    assert [report.config.name for report in m2_report.reports] == [
        config.name for config in market.configs
    ]
    assert {check.key: check.passed for check in m2_report.checklist} == {
        "nine_checks": True,
        "anchor": True,
        "parity": True,
        "lineage": True,
        "three_config_reports": True,
        "config_version": True,
        "reports_persisted": True,
    }

    for config_report in m2_report.reports:
        assert config_report.nine_complete
        assert config_report.version is not None
        assert config_report.version.strategy_id >= 100
        assert config_report.report_path is not None
        assert config_report.report_path.exists()
        payload = json.loads(config_report.report_path.read_text(encoding="utf-8"))
        assert payload["strategy"]["version"]["strategy_id"] == (config_report.version.strategy_id)
        assert payload["strategy"]["version"]["config_hash"] == (config_report.config.config_hash)
        assert payload["replay"]["passed"]
        assert set(payload["checks"]) == set(VALIDATION_KEYS)

    assert m2_report.report_path is not None
    assert m2_report.report_path.exists()
    suite = json.loads(m2_report.report_path.read_text(encoding="utf-8"))
    assert suite["passed"] is True
    assert len(suite["configs"]) == len(market.configs)
    assert len(suite["checklist"]) == 7
    assert "NaN" not in m2_report.to_json()

    saved = m2_report.save(tmp_path / "suite.json")
    assert json.loads(saved.read_text(encoding="utf-8"))["passed"] is True


def test_m2_report_empty_configs_is_not_green(market: _Market, tmp_path: Path) -> None:
    report = run_m2_validation(
        [],
        market.data,
        market.m2_settings,
        output_dir=tmp_path,
    )
    assert report.passed is False
    checks = {check.key: check.passed for check in report.checklist}
    assert checks["nine_checks"] is False
    assert checks["lineage"] is False
    assert checks["three_config_reports"] is False
    assert checks["config_version"] is False
    assert checks["reports_persisted"] is False
    assert report.report_path is not None and report.report_path.exists()
