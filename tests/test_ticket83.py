"""票 83：参数单一来源、配置扩展、53 条战法库与因子目录元数据。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.repository import _factor_row, _factor_summary
from quant.factor.bootstrap import discover_factor_specs
from quant.strategy.config import StrategyConfig
from quant.strategy.factory import FACTORY_CONFIGS
from quant.strategy.library import (
    STRATEGY_LIBRARY,
    build_library_payload,
    library_entries,
    library_summary,
)
from quant.strategy.params import (
    PARAMS,
    param_keys,
    param_specs,
    resolve_params,
    unknown_params,
)

BASE_CONFIG: dict[str, Any] = {
    "name": "参数中心测试",
    "factors": [{"name": "momentum_20", "weight": 1.0}],
    "selection": {"top_n": 5},
}


# ---- 参数单一来源 ----


def test_resolve_params_returns_defaults_and_applies_overrides() -> None:
    resolved = resolve_params()
    assert set(resolved) == set(PARAMS)
    for key, spec in PARAMS.items():
        assert resolved[key] == spec.value
    assert resolved["kv_shrink"] == 0.8

    overridden = resolve_params({"kv_shrink": 0.6, "d_max_short": 0.12, "swing_k": None})
    assert overridden["kv_shrink"] == 0.6
    assert overridden["d_max_short"] == 0.12
    assert overridden["swing_k"] == PARAMS["swing_k"].value


def test_resolve_params_rejects_unknown_and_non_numeric_values() -> None:
    assert unknown_params({"kv_shrink": 0.6}) == []
    assert unknown_params({"kv_shink": 0.6}) == ["kv_shink"]
    assert unknown_params(None) == []
    with pytest.raises(ValueError, match="kv_shink"):
        resolve_params({"kv_shink": 0.6})
    with pytest.raises(ValueError, match="数值"):
        resolve_params({"kv_shrink": "0.6"})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="数值"):
        resolve_params({"kv_shrink": True})


def test_param_specs_are_serializable_and_complete() -> None:
    specs = param_specs()
    assert len(specs) == len(PARAMS) == 28
    assert param_keys() == tuple(PARAMS)
    assert all(set(item) == {"key", "value", "unit", "description", "source"} for item in specs)
    assert {item["key"] for item in specs} == set(PARAMS)


# ---- StrategyConfig 扩展字段 ----


def test_strategy_config_new_fields_default_and_are_hash_stable() -> None:
    legacy = StrategyConfig.model_validate(BASE_CONFIG)
    assert legacy.entry_timing == "close_next_open"
    assert legacy.auto_grade is None
    assert legacy.required_fields == []
    assert legacy.params == {}
    payload = legacy.to_dict()
    assert "entry_timing" not in payload
    assert "auto_grade" not in payload
    assert "required_fields" not in payload
    assert "params" not in payload
    # 默认字段不进入 hash 输入：显式写默认值也应得到同一配置哈希
    explicit = StrategyConfig.model_validate(
        {**BASE_CONFIG, "entry_timing": "close_next_open", "required_fields": []}
    )
    assert explicit.config_hash == legacy.config_hash


def test_strategy_config_keeps_explicit_new_fields_and_validates_params() -> None:
    config = StrategyConfig.model_validate(
        {
            **BASE_CONFIG,
            "entry_timing": "auction_925",
            "auto_grade": "A",
            "required_fields": ["hfq_close", "volume"],
            "params": {"kv_shrink": 0.7},
        }
    )
    payload = config.to_dict()
    assert payload["entry_timing"] == "auction_925"
    assert payload["auto_grade"] == "A"
    assert payload["required_fields"] == ["hfq_close", "volume"]
    assert payload["params"] == {"kv_shrink": 0.7}

    with pytest.raises(ValueError, match="kv_shink"):
        StrategyConfig.model_validate({**BASE_CONFIG, "params": {"kv_shink": 0.6}})
    with pytest.raises(ValueError, match="number"):
        StrategyConfig.model_validate({**BASE_CONFIG, "params": {"kv_shrink": "x"}})


# ---- 53 条战法目录 ----


def test_library_has_53_unique_doctrines_with_expected_grades() -> None:
    entries = library_entries()
    assert len(entries) == 53
    ids = [entry["strategy_id"] for entry in entries]
    assert len(set(ids)) == 53
    assert ids[0] == "S01" and ids[-1] == "S53"
    assert set(ids) == {f"S{index:02d}" for index in range(1, 54)}

    summary = library_summary(entries)
    assert summary["total"] == 53
    assert summary["supported"] + summary["degraded"] + summary["not_supported"] == 53
    assert summary["by_grade"] == {"A": 13, "B": 28, "C": 12}


def test_library_entries_reference_known_configs_factors_and_params() -> None:
    spec_names = {spec.name for spec in discover_factor_specs()}
    for entry in STRATEGY_LIBRARY:
        assert entry.grade in {"A", "B", "C"}
        assert entry.status in {"supported", "degraded", "not_supported"}
        for config_name in entry.config_names:
            assert config_name in FACTORY_CONFIGS, config_name
        for factor_name in entry.factor_names:
            assert factor_name in spec_names, factor_name
        for key in entry.params:
            assert key in PARAMS, key
        if entry.status == "degraded":
            assert entry.degraded_reason


def test_library_summary_matches_doctrine_statuses() -> None:
    statuses = [entry.status for entry in STRATEGY_LIBRARY]
    summary = library_summary()
    assert summary["supported"] == statuses.count("supported")
    assert summary["degraded"] == statuses.count("degraded")
    assert summary["not_supported"] == statuses.count("not_supported")


def test_build_library_payload_merges_latest_strategy_and_backtest() -> None:
    strategies = [
        {
            "strategy_id": 1,
            "name": "S19均线趋势低吸",
            "version": 1,
            "status": "draft",
            "config_hash": "a",
        },
        {
            "strategy_id": 2,
            "name": "S19均线趋势低吸",
            "version": 3,
            "status": "active",
            "config_hash": "b",
        },
    ]
    runs = [
        {
            "run_id": 11,
            "strategy_name": "S19均线趋势低吸",
            "status": "done",
            "metrics": {"total_return": 0.1, "max_drawdown": -0.05, "n_trades": 4},
            "created_at": "2026-12-01T10:00:00",
        }
    ]

    payload = build_library_payload(strategies, runs)
    by_id = {entry["strategy_id"]: entry for entry in payload["entries"]}
    s19 = by_id["S19"]
    assert s19["saved"]["strategy_id"] == 2
    assert s19["last_backtest"]["run_id"] == 11
    assert s19["last_backtest"]["n_trades"] == 4
    assert by_id["S01"]["last_backtest"] is None
    assert payload["summary"]["total"] == 53


# ---- API 端点 ----


class _FakeLibraryRepository:
    def __init__(self) -> None:
        self.calls = 0

    def strategy_library(self) -> dict[str, Any]:
        self.calls += 1
        return build_library_payload([], [])


def test_strategy_library_and_params_endpoints() -> None:
    repo = _FakeLibraryRepository()
    client = TestClient(create_app(repo=repo, static_dir=Path("/nonexistent")))

    library = client.get("/api/strategy-library")
    assert library.status_code == 200
    body = library.json()
    assert body["summary"]["total"] == 53
    assert len(body["entries"]) == 53
    assert repo.calls == 1

    params = client.get("/api/strategy/params")
    assert params.status_code == 200
    rows = params.json()
    assert len(rows) == len(PARAMS)
    assert rows[0]["key"] in PARAMS


# ---- 因子目录元数据 ----


def _factor_row_values(metadata: dict[str, Any]) -> list[Any]:
    return [
        7,
        "s37_chip_concentration",
        "tech",
        "quant.factor.factors.war_degraded.s37_chip_concentration",
        {},
        [],
        1,
        "active",
        "system",
        "S37 筹码集中度(降级)",
        "描述",
        metadata,
    ]


def test_factor_row_exposes_rule_version_and_missing_flags() -> None:
    row = _factor_row(_factor_row_values({"rule_version": "v3.1", "data_missing_flags": ["cyq90"]}))
    assert row["rule_version"] == "v3.1"
    assert row["data_missing_flags"] == ["cyq90"]

    fallback = _factor_row(_factor_row_values({}))
    assert fallback["rule_version"] == "v1"
    assert fallback["data_missing_flags"] == []


def test_factor_summary_exposes_rule_version_and_missing_flags() -> None:
    spec = next(item for item in discover_factor_specs() if item.name == "s37_chip_concentration")
    summary = _factor_summary(99, spec)
    assert summary["rule_version"] == "v3.1"
    assert summary["data_missing_flags"] == ["cyq90"]

    plain = next(item for item in discover_factor_specs() if item.name == "momentum_20")
    plain_summary = _factor_summary(1, plain)
    assert plain_summary["rule_version"] == f"v{plain.version}"
    assert plain_summary["data_missing_flags"] == []
