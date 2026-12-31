"""票 106：动作编译器 —— patch / 模板策略 / 权重归一化与增量上限。"""

from __future__ import annotations

import json

import pytest

from quant.research_ai.actions import ActionName
from quant.research_ai.compiler import (
    MAX_CUMULATIVE_WEIGHT_DELTA,
    MAX_WEIGHT_DELTA,
    compile_action,
    compile_adjust_weights,
    compile_control,
    compile_patch_config,
    compile_propose_strategy,
    config_diff,
)
from quant.research_ai.errors import ActionError, Code
from quant.research_ai.resolver import ResolverError
from quant.strategy.config import StrategyConfig
from quant.strategy.factory import factory_config_dicts, factory_template_dict

TEMPLATE = next(item for item in factory_config_dicts() if len(item.get("factors", [])) >= 2)
TEMPLATE_NAME = TEMPLATE["name"]
BASE = StrategyConfig.from_dict(factory_template_dict(TEMPLATE_NAME))
TOP_N = BASE.to_dict()["selection"]["top_n"]
FACTOR = BASE.factors[0].name
SMALL_BASE = StrategyConfig.from_dict(
    {
        "name": "小权重测试",
        "factors": [
            {"name": "mom_20", "weight": 0.1},
            {"name": "quality_roe", "weight": 0.9},
        ],
        "exit_rules": {"stop_loss": 0.08},
    },
    known_factors={"mom_20", "quality_roe"},
)


class _NoDb:
    def cursor(self):  # noqa: ANN201
        raise AssertionError("编译器不应访问数据库")

    def __getattr__(self, name: str):  # noqa: ANN401
        raise AssertionError(f"编译器不应访问数据库：{name}")


@pytest.fixture(autouse=True)
def _no_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("编译器不应写 strategy_config")

    monkeypatch.setattr("quant.strategy.store.save_strategy_config", _boom)
    monkeypatch.setattr("quant.strategy.factory.install_factory_configs", _boom)


def test_patch_compiles_draft_and_diff() -> None:
    compiled = compile_patch_config(
        BASE, [{"op": "set", "path": "selection.top_n", "value": TOP_N + 1}]
    )
    assert compiled.status == "compiled" and compiled.trial_required
    assert compiled.config is not None
    assert compiled.config.selection.top_n == TOP_N + 1
    assert compiled.diff == {"selection.top_n": {"before": TOP_N, "after": TOP_N + 1}}
    assert compiled.config_hash == compiled.resolved_config_hash
    assert compiled.config_hash == compiled.config.config_hash
    assert compiled.config_schema_version == 1
    json.dumps(compiled.to_dict(), ensure_ascii=False)


def test_equivalent_patch_is_noop() -> None:
    compiled = compile_patch_config(
        BASE, [{"op": "set", "path": "selection.top_n", "value": TOP_N}]
    )
    assert compiled.status == "noop"
    assert compiled.code == "NOOP_PATCH"
    assert compiled.trial_required is False
    assert compiled.config is None


def test_propose_strategy_uses_template_without_installing() -> None:
    compiled = compile_propose_strategy(
        {"template": TEMPLATE_NAME, "selection": {"top_n": TOP_N + 2}, "hypothesis": "h"},
        conn=_NoDb(),
    )
    assert compiled.status == "compiled"
    assert compiled.config is not None
    assert compiled.config.name == TEMPLATE_NAME
    assert compiled.config.selection.top_n == TOP_N + 2
    # 模板其余字段原样保留
    assert compiled.config.exit_rules == BASE.exit_rules
    assert compiled.diff["selection.top_n"]["after"] == TOP_N + 2

    with pytest.raises(KeyError):
        compile_propose_strategy({"template": "不存在模板", "hypothesis": "h"})
    with pytest.raises(ResolverError) as excinfo:
        compile_propose_strategy(
            {"baseline_version": 1, "baseline_name": TEMPLATE_NAME, "hypothesis": "h"}
        )
    assert excinfo.value.code == "BASELINE_NOT_FOUND"


def test_adjust_weights_normalizes_and_reports_collateral() -> None:
    before = {item.name: item.weight for item in BASE.factors}
    compiled = compile_adjust_weights(BASE, {FACTOR: 0.05})
    assert compiled.status == "compiled"
    assert compiled.config is not None
    after = {item.name: item.weight for item in compiled.config.factors}
    assert after[FACTOR] > before[FACTOR]
    assert sum(after.values()) == pytest.approx(1.0, abs=1e-9)
    assert FACTOR in compiled.normalized_fields
    assert compiled.collateral_changes
    # 数组整体替换：diff 落在 factors，而不是逐权重路径
    assert "factors" in compiled.diff

    # 未点名因子不被暗改权重值：归一化后的变化必须出现在 collateral 中
    for name, change in compiled.collateral_changes.items():
        assert after[name] == pytest.approx(change["after"])


def test_weight_delta_limits() -> None:
    with pytest.raises(ResolverError) as excinfo:
        compile_adjust_weights(BASE, {FACTOR: MAX_WEIGHT_DELTA + 0.01})
    assert excinfo.value.code == "INVALID_VALUE"
    assert excinfo.value.detail["limit"] == MAX_WEIGHT_DELTA

    with pytest.raises(ResolverError) as excinfo:
        compile_adjust_weights(BASE, {FACTOR: 0.1}, prior_deltas={FACTOR: 0.25})
    assert excinfo.value.code == "INVALID_VALUE"
    assert excinfo.value.detail["limit"] == MAX_CUMULATIVE_WEIGHT_DELTA
    assert excinfo.value.detail["cumulative"] == pytest.approx(0.35)

    # 累计恰好到上限仍允许
    allowed = compile_adjust_weights(BASE, {FACTOR: 0.1}, prior_deltas={FACTOR: 0.2})
    assert allowed.status == "compiled"

    with pytest.raises(ResolverError) as excinfo:
        compile_adjust_weights(SMALL_BASE, {"mom_20": -0.1})
    assert excinfo.value.code == "WEIGHT_NON_POSITIVE"


def test_control_actions_and_disabled_factor_actions() -> None:
    stop = compile_action(ActionName.STOP, {"conclusion": "无信号"})
    assert stop.status == "control" and not stop.trial_required
    assert stop.payload == {"conclusion": "无信号"}
    diagnostics = compile_control(ActionName.REQUEST_DIAGNOSTICS, {"trial_id": 7})
    assert diagnostics.status == "control"

    with pytest.raises(ActionError) as excinfo:
        compile_action(ActionName.PROPOSE_FACTOR, {})
    assert excinfo.value.code is Code.ACTION_DISABLED
    with pytest.raises(ActionError):
        compile_control(ActionName.PATCH_CONFIG, {})

    with pytest.raises(ResolverError):
        compile_action(
            ActionName.PATCH_CONFIG,
            {"ops": [{"op": "set", "path": "selection.top_n", "value": TOP_N + 1}]},
        )


def test_config_diff_treats_lists_as_leaves() -> None:
    assert config_diff({"a": {"b": 1}}, {"a": {"b": 2}}) == {"a.b": {"before": 1, "after": 2}}
    assert config_diff({"a": [1, 2]}, {"a": [1, 3]}) == {"a": {"before": [1, 2], "after": [1, 3]}}
    assert config_diff({"a": 1}, {"a": 1}) == {}
