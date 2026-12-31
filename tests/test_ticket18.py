"""票 18 测试：ConfigurableStrategy + 出厂三配置。"""

from __future__ import annotations

import json
from datetime import date
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from psycopg.connection import Connection

from quant.factor.engine import FactorData
from quant.factor.factors.pb import pb as pb_factor
from quant.factor.preprocess import KNOWN_PREPROCESS_STEPS, negate
from quant.strategy.config import (
    FilterConfig,
    StrategyConfig,
    StrategyConfigError,
    load_strategy_config,
    strategy_config_json_schema,
    validate_strategy_config,
)
from quant.strategy.engine import ConfigurableStrategy, Signal, signals_to_dicts
from quant.strategy.factory import (
    FACTORY_CONFIGS,
    factory_config_dicts,
    factory_configs,
    get_factory_config,
    install_factory_configs,
)
from quant.strategy.filters import apply_filters
from quant.strategy.store import (
    clone_strategy,
    delete_strategy,
    get_signals,
    get_strategy,
    list_strategies,
    save_signals,
    save_strategy_config,
    set_strategy_status,
)

DATES = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
SYMBOLS = ["S1", "S2", "S3", "S4", "S5", "S6", "S7"]

# symbol: board, industry, is_st, tradestatus, limit_up, limit_down, circ_mv(亿), roe, debt_ratio
META_SPEC = {
    "S1": ("主板", "电子", False, 1, False, False, 100.0, 0.15, 0.50),
    "S2": ("主板", "银行", False, 1, False, False, 50.0, 0.12, 0.90),
    "S3": ("创业板", "电子", False, 1, False, False, 200.0, 0.20, 0.30),
    "S4": ("科创板", "医药", True, 1, False, False, 80.0, 0.05, 0.60),
    "S5": ("北交所", "医药", False, 0, False, False, 30.0, 0.10, 0.40),
    "S6": ("主板", "电子", False, 1, True, False, 5000.0, 0.18, 0.80),
    "S7": ("主板", "计算机", False, 1, False, True, 150.0, 0.25, 0.20),
}

FACTOR_NAMES = [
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
]


def make_meta(dates: list[date] = DATES) -> pd.DataFrame:
    rows = []
    for dt in dates:
        for symbol, spec in META_SPEC.items():
            board, industry, is_st, status, limit_up, limit_down, circ_mv, roe, debt = spec
            rows.append(
                {
                    "trade_date": dt,
                    "symbol": symbol,
                    "board": board,
                    "industry": industry,
                    "is_st": is_st,
                    "tradestatus": status,
                    "limit_up": limit_up,
                    "limit_down": limit_down,
                    "circ_mv": circ_mv,
                    "roe": roe,
                    "debt_ratio": debt,
                }
            )
    return pd.DataFrame(rows).set_index(["trade_date", "symbol"])


def make_panel(base: float, slope: float = 1.0) -> pd.DataFrame:
    row = {symbol: base + slope * j for j, symbol in enumerate(SYMBOLS)}
    return pd.DataFrame(
        [dict(row) for _ in DATES],
        index=pd.Index(DATES),
    )


def make_factor_panels() -> dict[str, pd.DataFrame]:
    return {
        name: make_panel(base=float(idx + 1), slope=0.5 + 0.1 * idx)
        for idx, name in enumerate(FACTOR_NAMES)
    }


def open_filters(**overrides) -> dict:
    base = {
        "st": True,
        "suspend": True,
        "limit": True,
        "industry_exclude": [],
    }
    base.update(overrides)
    return base


def make_config(**overrides) -> StrategyConfig:
    data = {
        "name": "测试策略",
        "factors": [
            {"name": "momentum_20", "weight": 0.6, "pre": ["zscore"]},
            {"name": "roe_ttm", "weight": 0.4, "pre": ["zscore"]},
        ],
        "filters": open_filters(),
        "selection": {"top_n": 2, "max_weight": 0.5, "weighting": "fixed"},
    }
    data.update(overrides)
    return load_strategy_config(data)


def make_engine(config: StrategyConfig, **kwargs) -> ConfigurableStrategy:
    panels = make_factor_panels()
    required = {
        *config.factor_names,
        *config.filters.factor_min,
        *config.filters.factor_max,
    }
    for name in required - panels.keys():
        panels[name] = pd.DataFrame(1.0, index=DATES, columns=SYMBOLS)
    return ConfigurableStrategy(
        config,
        factor_panels=panels,
        meta=make_meta(),
        **kwargs,
    )


def mock_conn():
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


# ---- 验收 1：多因子综合 v1 历史日 TopN + 分数 + 因子贡献 ----


def test_multi_factor_factory_topn_with_contributions():
    config = get_factory_config("多因子综合v1")
    engine = make_engine(config)
    signals = engine.generate_signals(DATES[-1])

    assert signals
    assert len(signals) <= config.selection.top_n
    assert [s.rank for s in signals] == list(range(1, len(signals) + 1))
    expected_weight = min(1.0 / len(signals), config.selection.max_weight)
    assert [s.weight for s in signals] == pytest.approx([expected_weight] * len(signals))

    for signal in signals:
        assert signal.trade_date == DATES[-1]
        assert set(signal.factor_contributions) == set(config.factor_names)
        assert sum(signal.factor_contributions.values()) == pytest.approx(signal.score)
        assert len(signal.reason_codes) <= 2


def test_scores_match_manual_calculation():
    config = make_config()
    engine = make_engine(config)
    signals = engine.generate_signals(DATES[-1])

    mom = make_factor_panels()["momentum_20"].loc[DATES[-1]]
    roe = make_factor_panels()["roe_ttm"].loc[DATES[-1]]
    z_mom = (mom - mom.mean()) / mom.std()
    z_roe = (roe - roe.mean()) / roe.std()
    expected = 0.6 * z_mom + 0.4 * z_roe
    expected_top2 = list(expected.sort_values(ascending=False).index[:2])

    assert [s.symbol for s in signals] == expected_top2
    for signal in signals:
        assert signal.score == pytest.approx(expected[signal.symbol])
        assert signal.factor_contributions["momentum_20"] == pytest.approx(
            0.6 * z_mom[signal.symbol]
        )
        assert signal.factor_contributions["roe_ttm"] == pytest.approx(0.4 * z_roe[signal.symbol])


def test_reason_codes_are_top_contributors():
    config = make_config()
    signals = make_engine(config).generate_signals(DATES[-1])
    for signal in signals:
        positive = sorted(
            ((name, value) for name, value in signal.factor_contributions.items() if value > 0),
            key=lambda item: item[1],
            reverse=True,
        )
        expected = [name for name, _ in positive[:2]]
        assert signal.reason_codes == expected


def test_signal_serialization_roundtrip():
    signals = make_engine(make_config()).generate_signals(DATES[-1])
    payload = json.dumps(signals_to_dicts(signals), ensure_ascii=False)
    restored = json.loads(payload)
    assert restored[0]["trade_date"] == DATES[-1].isoformat()
    assert "factor_contributions" in restored[0]


# ---- 验收 2：非法配置被拒绝且错误可读 ----


def test_unknown_factor_rejected():
    with pytest.raises(StrategyConfigError) as exc:
        load_strategy_config(
            {
                "name": "bad",
                "factors": [
                    {"name": "no_such_factor", "weight": 0.6},
                    {"name": "pb", "weight": 0.4},
                ],
            }
        )
    message = str(exc.value)
    assert "未知因子" in message
    assert "no_such_factor" in message


def test_weight_sum_not_one_rejected():
    with pytest.raises(StrategyConfigError) as exc:
        load_strategy_config(
            {
                "name": "bad",
                "factors": [
                    {"name": "pb", "weight": 0.6},
                    {"name": "pe_ttm", "weight": 0.3},
                ],
            }
        )
    assert "权重之和必须为 1.0" in str(exc.value)


def test_out_of_range_params_rejected():
    with pytest.raises(StrategyConfigError) as exc:
        load_strategy_config(
            {
                "name": "bad",
                "factors": [{"name": "pb", "weight": 1.0}],
                "selection": {"top_n": 0, "max_weight": 1.5},
            }
        )
    message = str(exc.value)
    assert "selection.top_n" in message
    assert "selection.max_weight" in message


def test_unknown_preprocess_rejected():
    with pytest.raises(StrategyConfigError) as exc:
        load_strategy_config(
            {
                "name": "bad",
                "factors": [{"name": "pb", "weight": 1.0, "pre": ["magic"]}],
            }
        )
    assert "未知预处理步骤" in str(exc.value)


def test_unknown_board_and_bad_mktcap_rejected():
    with pytest.raises(StrategyConfigError) as exc:
        load_strategy_config(
            {
                "name": "bad",
                "factors": [{"name": "pb", "weight": 1.0}],
                "filters": {"board": ["创业板", "外星板"], "mktcap": [100, 10]},
            }
        )
    message = str(exc.value)
    assert "未知板块" in message
    assert "市值区间" in message


def test_bad_backtest_params_rejected():
    with pytest.raises(StrategyConfigError) as exc:
        load_strategy_config(
            {
                "name": "bad",
                "factors": [{"name": "pb", "weight": 1.0}],
                "backtest": {
                    "start": "2025-01-01",
                    "end": "2024-01-01",
                    "deal": "next_week",
                    "benchmark": "300",
                },
            }
        )
    message = str(exc.value)
    assert "backtest" in message


def test_validate_returns_error_list():
    errors = validate_strategy_config({"name": "bad", "factors": [{"name": "pb", "weight": 0.5}]})
    assert errors
    assert any("权重" in err for err in errors)
    assert validate_strategy_config(factory_config_dicts()[0]) == []


def test_json_schema_exposed():
    schema = strategy_config_json_schema()
    assert schema["title"] == "StrategyConfig"
    assert {"name", "factors", "filters", "selection", "backtest"} <= set(schema["properties"])


# ---- 验收 3：过滤器逐项可验证 ----


def test_default_filters_exclude_st_suspended_and_limit():
    meta = make_meta().xs(DATES[-1], level="trade_date")
    result = apply_filters(meta, FilterConfig())
    assert result.eligible == ["S1", "S2", "S3"]
    assert result.excluded["S4"] == "st"
    assert result.excluded["S5"] == "suspend"
    assert result.excluded["S6"] == "limit"
    assert result.excluded["S7"] == "limit"


def test_board_filter():
    meta = make_meta().xs(DATES[-1], level="trade_date")
    result = apply_filters(meta, FilterConfig(board=["创业板"], st=True, suspend=True, limit=True))
    assert result.eligible == ["S3"]


def test_mktcap_filter_uses_yi_units():
    meta = make_meta().xs(DATES[-1], level="trade_date")
    result = apply_filters(
        meta,
        FilterConfig(mktcap=(60, 150), st=True, suspend=True, limit=True),
    )
    assert result.eligible == ["S1", "S4", "S7"]


def test_industry_black_and_white_list():
    meta = make_meta().xs(DATES[-1], level="trade_date")
    black = apply_filters(
        meta,
        FilterConfig(industry_exclude=["银行"], st=True, suspend=True, limit=True),
    )
    assert "S2" not in black.eligible
    assert black.excluded["S2"] == "industry"

    white = apply_filters(
        meta,
        FilterConfig(industry_include=["电子"], st=True, suspend=True, limit=True),
    )
    assert white.eligible == ["S1", "S3", "S6"]


def test_roe_and_debt_filters():
    meta = make_meta().xs(DATES[-1], level="trade_date")
    result = apply_filters(
        meta,
        FilterConfig(
            roe_min=0.15,
            debt_ratio_max=0.5,
            st=True,
            suspend=True,
            limit=True,
        ),
    )
    assert result.eligible == ["S1", "S3", "S7"]
    assert result.excluded["S4"] == "roe"
    assert result.excluded["S6"] == "debt_ratio"


def test_limit_true_allows_limit_stocks():
    meta = make_meta().xs(DATES[-1], level="trade_date")
    result = apply_filters(
        meta,
        FilterConfig(st=True, suspend=True, limit=True, board=["主板"]),
    )
    assert "S6" in result.eligible
    assert "S7" in result.eligible


def test_filter_missing_meta_column_raises_readable_error():
    meta = make_meta().xs(DATES[-1], level="trade_date").drop(columns=["circ_mv"])
    with pytest.raises(ValueError) as exc:
        apply_filters(meta, FilterConfig(mktcap=(20, 1000)))
    message = str(exc.value)
    assert "circ_mv" in message
    assert "meta 需为单日截面" in message


# ---- 加权方式 ----


def test_equal_weighting_ignores_configured_weights():
    config = make_config(selection={"top_n": 2, "max_weight": 0.5, "weighting": "equal"})
    engine = make_engine(config)
    resolved = engine.resolve_factor_weights(DATES[-1])
    assert resolved == {"momentum_20": 0.5, "roe_ttm": 0.5}


def test_ic_weighted_proportional_to_abs_rank_ic():
    dates = pd.date_range("2024-01-02", periods=6, freq="B").date.tolist()
    symbols = ["A", "B", "C", "D", "E"]
    increasing = pd.DataFrame(
        [[1.0 + j for j in range(5)] for _ in dates], index=dates, columns=symbols
    )
    noise = pd.DataFrame([[1.0, 1.0, 1.0, 1.0, 1.0] for _ in dates], index=dates, columns=symbols)
    forward = increasing.copy()
    config = make_config(
        factors=[
            {"name": "momentum_20", "weight": 0.9, "pre": []},
            {"name": "roe_ttm", "weight": 0.1, "pre": []},
        ],
        selection={"top_n": 2, "weighting": "ic_weighted", "ic_lookback_days": 5},
    )
    meta = make_meta()
    engine = ConfigurableStrategy(
        config,
        factor_panels={"momentum_20": increasing, "roe_ttm": noise},
        meta=meta,
        forward_returns=forward,
    )
    resolved = engine.resolve_factor_weights(dates[-1])
    assert resolved["momentum_20"] == pytest.approx(1.0)
    assert resolved["roe_ttm"] == pytest.approx(0.0)


def test_ic_weighted_without_returns_falls_back_to_config():
    config = make_config(selection={"top_n": 2, "weighting": "ic_weighted"})
    engine = make_engine(config)
    assert engine.resolve_factor_weights(DATES[-1]) == {
        "momentum_20": 0.6,
        "roe_ttm": 0.4,
    }


# ---- 组合约束 ----


def test_max_weight_caps_equal_weight():
    config = make_config(selection={"top_n": 2, "max_weight": 0.3})
    signals = make_engine(config).generate_signals(DATES[-1])
    assert [s.weight for s in signals] == pytest.approx([0.3, 0.3])


def test_turnover_cap_blends_toward_previous_weights():
    config = make_config(selection={"top_n": 2, "max_weight": 0.5, "turnover_cap": 0.1})
    engine = make_engine(config)
    base = engine.generate_signals(DATES[-1])
    previous = {base[0].symbol: 0.8, base[1].symbol: 0.2}

    signals = engine.generate_signals(DATES[-1], previous_weights=previous)
    weights = {s.symbol: s.weight for s in signals}
    # 目标 0.5/0.5，单边换手 0.3 > 0.1 → α=1/3 → 0.7/0.3
    assert weights[base[0].symbol] == pytest.approx(0.7)
    assert weights[base[1].symbol] == pytest.approx(0.3)
    assert sum(weights.values()) == pytest.approx(1.0)


def test_turnover_cap_not_triggered_keeps_target():
    config = make_config(selection={"top_n": 2, "max_weight": 0.5, "turnover_cap": 0.3})
    engine = make_engine(config)
    base = engine.generate_signals(DATES[-1])
    previous = {s.symbol: s.weight for s in base}
    signals = engine.generate_signals(DATES[-1], previous_weights=previous)
    assert [s.weight for s in signals] == pytest.approx([0.5, 0.5])


# ---- 验收 4：三出厂配置各自可出历史榜单，血缘可追溯 ----


@pytest.mark.parametrize("name", list(FACTORY_CONFIGS))
def test_factory_config_generates_history(name):
    config = get_factory_config(name)
    engine = make_engine(config)
    history = engine.generate_history(DATES[0], DATES[-1])

    assert set(history) == set(DATES)
    for dt, signals in history.items():
        assert signals, f"{name} 在 {dt} 无信号"
        assert len(signals) <= config.selection.top_n
        assert all(s.trade_date == dt for s in signals)
        assert all(s.score != 0 for s in signals)


def test_factory_configs_are_distinct_and_valid():
    configs = factory_configs()
    assert len(configs) == len(FACTORY_CONFIGS)
    assert len({c.config_hash for c in configs}) == len(FACTORY_CONFIGS)
    assert get_factory_config("多因子综合v1").factor_names == [
        "momentum_20",
        "roe_ttm",
        "margin_change_5d",
        "turnover_5d",
        "limit_up_status",
    ]


def test_install_factory_configs_writes_lineage():
    conn, cursor = mock_conn()
    cursor.fetchone.side_effect = [
        row for index in range(1, len(FACTORY_CONFIGS) + 1) for row in (None, (index,))
    ]

    saved = install_factory_configs(
        conn,
        data_snapshot_date=date(2024, 1, 4),
        factor_versions={"momentum_20": 2},
    )

    assert [s.version for s in saved] == [1] * len(FACTORY_CONFIGS)
    assert all(s.created for s in saved)

    inserts = [
        call.args[1]
        for call in cursor.execute.call_args_list
        if "INSERT INTO strategy_config" in call.args[0]
    ]
    assert len(inserts) == len(FACTORY_CONFIGS)
    for params in inserts:
        lineage = json.loads(params[3])
        assert lineage["data_snapshot_date"] == "2024-01-04"
        assert lineage["factor_versions"] == {"momentum_20": 2}
        assert lineage["config_hash"]
        assert "weights" in lineage["params"]
        assert lineage["seed"] == 42


def test_save_same_config_is_idempotent_and_bumps_version_on_change():
    conn, cursor = mock_conn()
    config = get_factory_config("多因子综合v1")

    cursor.fetchone.side_effect = [(7, 2, config.to_dict(), "manual", None, None)]
    saved = save_strategy_config(conn, config)
    assert saved.created is False
    assert saved.strategy_id == 7
    assert saved.version == 2

    changed_data = config.to_dict()
    changed_data["selection"]["top_n"] = 25
    changed = StrategyConfig.from_dict(changed_data)
    cursor.fetchone.side_effect = [(7, 2, config.to_dict(), "manual", None, None), (8,)]
    saved2 = save_strategy_config(conn, changed)
    assert saved2.created is True
    assert saved2.version == 3


def test_save_active_version_retires_previous_active_same_name():
    conn, cursor = mock_conn()
    config = get_factory_config("多因子综合v1")
    changed_data = config.to_dict()
    changed_data["selection"]["top_n"] = 25
    changed = StrategyConfig.from_dict(changed_data)
    cursor.fetchone.side_effect = [(7, 2, config.to_dict(), "manual", None, None), (8,)]

    saved = save_strategy_config(conn, changed, status="active")

    assert saved.created is True
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    retire = [
        sql for sql in statements if "SET status = 'retired'" in sql and "status = 'active'" in sql
    ]
    assert len(retire) == 1


def test_activating_one_version_retires_other_active_versions():
    conn, cursor = mock_conn()
    config = get_factory_config("价值低估值v1")
    row = (3, config.name, 1, config.to_dict(), {"config_hash": config.config_hash}, "draft")
    cursor.fetchone.return_value = row
    cursor.rowcount = 1

    assert set_strategy_status(conn, 3, "active") is True

    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("status = 'retired'" in sql for sql in statements)


def test_stored_config_allows_manual_factor_names():
    """库里已有的人工因子不应在读取时被代码包扫描判成未知因子。"""
    conn, cursor = mock_conn()
    config = get_factory_config("动量反转v1")
    data = config.to_dict()
    data["factors"] = [{"name": "manual_alpha_1", "weight": 1.0, "pre": []}]
    data["filters"]["factor_min"] = {}
    row = (3, data["name"], 1, data, {}, "active")
    cursor.fetchone.return_value = row

    stored = get_strategy(conn, 3)

    assert stored is not None
    assert stored.config.factor_names == ["manual_alpha_1"]


def test_clone_strategy_creates_new_name_with_lineage():
    conn, cursor = mock_conn()
    config = get_factory_config("动量反转v1")
    source_row = (
        5,
        config.name,
        1,
        config.to_dict(),
        {"config_hash": config.config_hash},
        "active",
    )
    cursor.fetchone.side_effect = [source_row, None, (11,)]

    saved = clone_strategy(conn, 5, "动量反转-实验版")

    assert saved.name == "动量反转-实验版"
    assert saved.created is True

    inserts = [
        call.args[1]
        for call in cursor.execute.call_args_list
        if "INSERT INTO strategy_config" in call.args[0]
    ]
    assert len(inserts) == 1
    stored_config = json.loads(inserts[0][2])
    lineage = json.loads(inserts[0][3])
    assert stored_config["name"] == "动量反转-实验版"
    assert lineage["cloned_from"] == 5


def test_get_strategy_and_list_and_status():
    conn, cursor = mock_conn()
    config = get_factory_config("价值低估值v1")
    row = (3, config.name, 1, config.to_dict(), {"config_hash": config.config_hash}, "active")
    cursor.fetchone.return_value = row
    stored = get_strategy(conn, 3)
    assert stored is not None
    assert stored.config.name == config.name
    assert stored.status == "active"

    cursor.fetchall.return_value = [row]
    items = list_strategies(conn)
    assert len(items) == 1

    cursor.rowcount = 1
    assert set_strategy_status(conn, 3, "retired") is True
    with pytest.raises(ValueError):
        set_strategy_status(conn, 3, "unknown")


def test_delete_strategy_only_deletes_requested_version():
    conn, cursor = mock_conn()
    cursor.rowcount = 1

    assert delete_strategy(conn, 3) is True
    cursor.execute.assert_called_once_with(
        "DELETE FROM strategy_config WHERE strategy_id = %s", (3,)
    )

    cursor.rowcount = 0
    assert delete_strategy(conn, 99) is False


# ---- 验收 5：同配置同日重跑一致 ----


def test_same_config_same_day_is_deterministic():
    config = get_factory_config("多因子综合v1")
    first = make_engine(config).generate_signals(DATES[-1])
    second = make_engine(config).generate_signals(DATES[-1])

    assert signals_to_dicts(first) == signals_to_dicts(second)
    assert json.dumps(signals_to_dicts(first), sort_keys=True) == json.dumps(
        signals_to_dicts(second), sort_keys=True
    )


def test_generate_on_unknown_date_raises():
    engine = make_engine(make_config())
    with pytest.raises(ValueError) as exc:
        engine.generate_signals(date(2025, 1, 1))
    assert "不在可用 meta 日期内" in str(exc.value)


def test_missing_factor_panel_raises():
    with pytest.raises(ValueError) as exc:
        ConfigurableStrategy(
            make_config(),
            factor_panels={"momentum_20": make_panel(1)},
            meta=make_meta(),
        )
    assert "缺少因子数据" in str(exc.value)


# ---- 信号落库 ----


def test_save_and_get_signals():
    conn, cursor = mock_conn()
    signals = make_engine(make_config()).generate_signals(DATES[-1])

    cursor.rowcount = 0  # 整集替换：本次榜单一行都没掉出去（重放同一份榜）
    cursor.fetchall.return_value = [(signal.symbol,) for signal in signals]
    write = save_signals(conn, 1, DATES[-1], signals)
    assert (write.inserted, write.deleted) == (len(signals), 0)
    insert_calls = [
        call
        for call in cursor.execute.call_args_list
        if "INSERT INTO strategy_signal" in call.args[0]
    ]
    assert len(insert_calls) == len(signals)
    drop_calls = [
        call
        for call in cursor.execute.call_args_list
        if "DELETE FROM strategy_signal" in call.args[0]
    ]
    assert len(drop_calls) == 1  # 票 57：写完必须按符号集合清掉掉出榜单的旧行
    assert sorted(drop_calls[0].args[1][2]) == sorted(signal.symbol for signal in signals)

    cursor.fetchall.return_value = [
        (
            s.trade_date,
            s.symbol,
            s.score,
            s.weight,
            json.dumps(s.reason_codes),
            json.dumps(s.factor_contributions),
        )
        for s in signals
    ]
    loaded = get_signals(conn, 1, DATES[-1])
    assert [s.symbol for s in loaded] == [s.symbol for s in signals]
    assert loaded[0].factor_contributions == pytest.approx(signals[0].factor_contributions)
    assert loaded[0].rank == 1


# ---- 新增因子/预处理 ----


def test_pb_factor_inverse_pb():
    factor_data = FactorData(pb=pd.DataFrame({"A": [10.0, 20.0, -1.0]}))
    result = pb_factor(factor_data, {})
    assert result["A"].tolist()[0] == pytest.approx(0.1)
    assert result["A"].tolist()[1] == pytest.approx(0.05)
    assert np.isnan(result["A"].tolist()[2])


def test_negate_preprocess_available():
    assert "negate" in KNOWN_PREPROCESS_STEPS
    df = pd.DataFrame({"A": [1.0, -1.0]})
    assert negate(df)["A"].tolist() == [-1.0, 1.0]


def test_signal_dataclass_fields():
    signal = Signal(
        trade_date=DATES[-1],
        symbol="S1",
        rank=1,
        score=1.0,
        weight=0.5,
        factor_contributions={"momentum_20": 1.0},
        reason_codes=["momentum_20"],
    )
    assert signal.to_dict()["trade_date"] == DATES[-1].isoformat()
