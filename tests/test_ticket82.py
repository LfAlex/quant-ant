"""票 82：B 层日线降级战法（S10/S15/S35/S37）因子、配置与报告降级标注。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg
import pytest

from quant.api.repository import _factor_summary
from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.core.config import get_settings
from quant.factor.bootstrap import discover_factor_specs
from quant.factor.engine import FactorData
from quant.factor.factors.war_degraded import (
    s10_second_wave,
    s15_n_pattern,
    s35_dow_confirm,
    s37_chip_concentration,
)
from quant.portfolio.paper import rebuild_paper_portfolios
from quant.strategy.config import load_strategy_config
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.factory import (
    FACTORY_CONFIGS,
    get_factory_config,
    install_factory_configs,
)
from quant.strategy.store import save_strategy_config

DEGRADED_NAMES = {
    "s10_second_wave": "daily_only_approximation",
    "s15_n_pattern": "daily_only_approximation",
    "s35_dow_confirm": "daily_only_approximation",
    "s37_chip_concentration": "chip_data_missing",
}
DEGRADED_CONFIGS = {
    "S10龙回头": "daily_only_approximation",
    "S15N字": "daily_only_approximation",
    "S35道氏确认": "daily_only_approximation",
    "S37筹码集中": "chip_data_missing",
}


def _frame(values: list[float]) -> pd.DataFrame:
    dates = pd.date_range("2024-01-01", periods=len(values), freq="B")
    return pd.DataFrame({"600000.SH": values}, index=dates, dtype=float)


# ---- 因子注册与降级元数据 ----


def test_degraded_factor_specs_carry_reason_metadata():
    specs = {spec.name: spec for spec in discover_factor_specs()}

    for name, reason in DEGRADED_NAMES.items():
        spec = specs[name]
        assert spec.metadata["degraded"] is True
        assert spec.metadata["degraded_reason"] == reason


def test_factor_api_summary_exposes_degraded_metadata():
    spec = next(spec for spec in discover_factor_specs() if spec.name == "s37_chip_concentration")

    summary = _factor_summary(1, spec)

    assert summary["metadata"]["degraded"] is True
    assert summary["metadata"]["degraded_reason"] == "chip_data_missing"


# ---- S10 / S15：复用 N 字，S10 缩量阈值更严 ----


def _n_fixture(volume_shrink: float) -> FactorData:
    rows = 12
    closes = [10.0] * rows
    highs = [10.2] * rows
    lows = [9.8] * rows
    volumes = [100.0] * rows

    highs[7], lows[7], closes[7] = 11.0, 10.9, 11.0
    volumes[7] = 300.0
    closes[8], highs[8], lows[8] = 10.95, 11.0, 10.95
    volumes[8] = volume_shrink
    closes[9], highs[9], lows[9] = 11.2, 11.3, 11.0
    volumes[9] = 150.0
    closes[10], highs[10], lows[10] = 11.1, 11.15, 11.05

    raw = _frame(closes)
    return FactorData(
        hfq_close=raw,
        hfq_high=_frame(highs),
        hfq_low=_frame(lows),
        volume=_frame(volumes),
        raw_close=raw,
    )


def test_s10_second_wave_accepts_shrink_below_tight_threshold():
    # 回调量比 105/140≈0.75 < 0.8：S10 与 S15 都给出再起信号
    data = _n_fixture(volume_shrink=105.0)

    assert s10_second_wave(data, {}).iloc[9, 0] == 1.0
    assert s15_n_pattern(data, {}).iloc[9, 0] == 1.0


def test_s10_tightened_threshold_rejects_shrink_above_point_eight():
    # 回调量比 115/140≈0.82：S10（<0.8）不出信号，S15（<1.0）仍出
    data = _n_fixture(volume_shrink=115.0)

    assert s10_second_wave(data, {}).iloc[9, 0] == 0.0
    assert s15_n_pattern(data, {}).iloc[9, 0] == 1.0


# ---- S35：摆动高低点递进 + 放量突破前高 ----


def _dow_fixture(
    *,
    breakout_close: float = 14.0,
    breakout_volume: float = 200.0,
    breakout_high: float = 14.1,
    breakout_low: float = 13.9,
) -> FactorData:
    rows = 30
    highs = [10.0] * rows
    lows = [9.8] * rows
    closes = [10.0] * rows
    volumes = [100.0] * rows

    highs[5], lows[5], closes[5] = 11.0, 10.9, 10.5
    highs[10], lows[10], closes[10] = 9.6, 9.5, 9.7
    highs[15], lows[15], closes[15] = 12.0, 11.9, 11.5
    highs[20], lows[20], closes[20] = 9.7, 9.6, 9.8
    highs[25], lows[25], closes[25] = breakout_high, breakout_low, breakout_close
    volumes[25] = breakout_volume

    return FactorData(
        hfq_close=_frame(closes),
        hfq_high=_frame(highs),
        hfq_low=_frame(lows),
        volume=_frame(volumes),
    )


def test_s35_dow_confirm_signals_on_rising_swings_and_volume_breakout():
    data = _dow_fixture()

    result = s35_dow_confirm(data, {})

    assert result.iloc[25, 0] == 1.0
    assert result.iloc[24, 0] == 0.0
    # 摆动点不足两次时不可判定
    assert np.isnan(result.iloc[10, 0])


def test_s35_rejects_breakout_inside_prior_high_plus_atr():
    data = _dow_fixture(
        breakout_close=12.05,
        breakout_high=12.15,
        breakout_low=11.95,
    )

    assert s35_dow_confirm(data, {}).iloc[25, 0] == 0.0


def test_s35_rejects_breakout_without_volume_confirmation():
    data = _dow_fixture(breakout_volume=100.0)

    assert s35_dow_confirm(data, {}).iloc[25, 0] == 0.0


# ---- S37：无 CYQ90 数据时全 NaN，不伪造 ----


def test_s37_chip_concentration_is_all_nan_without_chip_data():
    data = FactorData(hfq_close=_frame([10.0] * 20))

    result = s37_chip_concentration(data, {})

    assert result.shape == (20, 1)
    assert result.isna().all().all()


# ---- 出厂配置：可校验 + 降级标记 ----


@pytest.mark.parametrize("name", list(DEGRADED_CONFIGS))
def test_degraded_factory_configs_validate_and_mark_reason(name: str):
    config = load_strategy_config(FACTORY_CONFIGS[name])

    assert config.degraded is True
    assert config.degraded_reason == DEGRADED_CONFIGS[name]
    assert config.filters.factor_min


_DATES = pd.bdate_range("2024-01-02", periods=30)
_SYMBOLS = ["600000.SH"]


def _bars() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "trade_date": day,
                "symbol": "600000.SH",
                "open": 10.0,
                "high": 10.2,
                "low": 9.8,
                "close": 10.0,
                "volume": 5_000_000.0,
            }
            for day in _DATES
        ]
    )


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
        },
        index=pd.MultiIndex.from_product([_DATES, _SYMBOLS], names=["trade_date", "symbol"]),
    )


def _run(config_name: str, signal_name: str, panel: pd.DataFrame):
    config = get_factory_config(config_name)
    strategy = ConfigurableStrategy(config, factor_panels={signal_name: panel}, meta=_meta())
    settings = StrategyRunSettings(
        start=_DATES[0].date(),
        end=_DATES[-1].date(),
        slippage=0.0,
        impact_coef=0.0,
        max_impact=0.0,
    )
    benchmark = pd.Series(3000.0, index=_DATES)
    return run_strategy_backtest(strategy, _bars(), benchmark, settings, rebalance="daily")


@pytest.mark.parametrize(
    ("config_name", "signal_name"),
    [
        ("S10龙回头", "s10_second_wave"),
        ("S15N字", "s15_n_pattern"),
        ("S35道氏确认", "s35_dow_confirm"),
    ],
)
def test_degraded_backtest_report_carries_degraded_fields(config_name: str, signal_name: str):
    panel = pd.DataFrame(index=_DATES, columns=_SYMBOLS, dtype=float)
    panel.loc[_DATES[5], "600000.SH"] = 1.0

    result = _run(config_name, signal_name, panel)

    assert result.degraded is True
    assert "daily_only_approximation" in result.degraded_reasons
    assert f"{signal_name}:daily_only_approximation" in result.degraded_reasons
    assert result.degraded_factors == {signal_name: "daily_only_approximation"}
    payload = result.to_dict()
    assert payload["degraded"] is True
    assert payload["degraded_factors"][signal_name] == "daily_only_approximation"


def test_s37_backtest_reports_missing_chip_data_without_fabricating():
    panel = pd.DataFrame(np.nan, index=_DATES, columns=_SYMBOLS)

    result = _run("S37筹码集中", "s37_chip_concentration", panel)

    assert result.trades == []
    assert "chip_data_missing" in result.degraded_reasons
    assert "s37_chip_concentration:chip_data_missing" in result.degraded_reasons
    assert result.data_missing_flags == ["s37_chip_concentration"]


# ---- 安装与模拟组合：降级配置不得默认跟随 ----

_SCHEMA = "ticket82_test"
_TABLES = ("strategy_config",)


def _connect_with_search_path(url: str):
    def factory() -> psycopg.Connection:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
        with conn.cursor() as cur:
            cur.execute(f"SET search_path TO {_SCHEMA}")
        return conn

    return factory


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    conn: psycopg.Connection | None = None
    try:
        admin = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with admin.cursor() as cur:
            for table in _TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑 scripts/bootstrap_db.sql")
            cur.execute(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {_SCHEMA}")
            for table in _TABLES:
                cur.execute(f"CREATE TABLE {_SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
        conn = _connect_with_search_path(get_settings().database_url)()
        yield conn
    finally:
        with contextlib.suppress(Exception), admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
        admin.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


@pytest.fixture
def clean(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.execute("TRUNCATE strategy_config RESTART IDENTITY CASCADE")


def test_install_factory_configs_stores_degraded_as_draft(pg: psycopg.Connection, clean: None):
    install_factory_configs(pg)

    with pg.cursor() as cur:
        cur.execute(
            "SELECT name, status FROM strategy_config WHERE name = ANY(%s)",
            (list(DEGRADED_CONFIGS),),
        )
        stored = dict(cur.fetchall())
        cur.execute("SELECT status FROM strategy_config WHERE name = '多因子综合v1'")
        baseline = cur.fetchone()

    assert stored and set(stored) == set(DEGRADED_CONFIGS)
    assert all(status == "draft" for status in stored.values())
    assert baseline is not None and baseline[0] == "active"


def test_rebuild_paper_portfolios_skips_degraded_strategy(pg: psycopg.Connection, clean: None):
    saved = save_strategy_config(pg, get_factory_config("S37筹码集中"), status="active")

    summaries = rebuild_paper_portfolios(
        pg,
        Path("/nonexistent"),
        trade_date=date(2024, 1, 8),
        strategy_ids=[saved.strategy_id],
        bars_loader=lambda *_args: pd.DataFrame(),
        benchmark_loader=lambda _name: None,
    )

    assert summaries == []
