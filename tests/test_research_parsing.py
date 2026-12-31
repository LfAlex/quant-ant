"""票 105：动作信封、响应解析、阶段开关与错误码。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from pydantic import ValidationError

from quant.factor.dsl import canonical
from quant.research_ai.actions import (
    STAGE1_ENABLED_ACTIONS,
    ActionEnvelope,
    ActionName,
    check_envelope,
)
from quant.research_ai.errors import ActionError, Code
from quant.research_ai.parsing import (
    MAX_RESPONSE_BYTES,
    RequestContext,
    handle_response,
    spec_hash,
)

FIELDS = {"close", "open", "high", "low", "volume", "amount", "pe_ttm", "pb", "roe", "ret_20"}
FULL_CTX = RequestContext(
    known_factors={"momentum_20", "reversal_5", "low_vol_60"},
    base_weights={"momentum_20": 0.4, "reversal_5": 0.3, "low_vol_60": 0.3},
    available_history=500,
    fields=FIELDS,
    existing_canonical={canonical({"op": "ts_mean", "args": [{"field": "close"}, 20]})},
    enabled_actions=frozenset(ActionName),
)
STAGE1_CTX = replace(FULL_CTX, enabled_actions=STAGE1_ENABLED_ACTIONS)


def env(action: str, payload: dict, reason: str = "测试") -> str:
    return json.dumps(
        {
            "schema_version": "research-action-v1",
            "action": action,
            "payload": payload,
            "reason": reason,
        },
        ensure_ascii=False,
    )


def nested(depth: int) -> dict:
    node: dict = {"field": "close"}
    for _ in range(depth):
        node = {"op": "ts_mean", "args": [node, 5]}
    return node


def _reject(raw: str | bytes, ctx: RequestContext = FULL_CTX, code: Code | None = None):
    receipt = handle_response(raw, ctx)
    assert not receipt.accepted, receipt
    if code is not None:
        assert receipt.code == code.value, receipt
    return receipt


# ---------------------------------------------------------------- 提取与解码


def test_extract_methods_and_repairs() -> None:
    plain = env("stop", {"conclusion": "无有效信号"})
    receipt = handle_response(plain, FULL_CTX)
    assert receipt.accepted and receipt.method == "whole" and not receipt.repaired

    receipt = handle_response("```json\n" + plain + "\n```", FULL_CTX)
    assert receipt.accepted and receipt.method == "fence"

    receipt = handle_response("我的分析如下：\n" + plain + "\n以上。", FULL_CTX)
    assert receipt.accepted and receipt.method == "braces"

    trailing = (
        '{"schema_version":"research-action-v1","action":"stop",'
        '"payload":{"conclusion":"x"},"reason":"r",}'
    )
    receipt = handle_response(trailing, FULL_CTX)
    assert receipt.accepted and receipt.repaired

    cjk = (
        '{"schema_version"："research-action-v1"，"action":"stop"，'
        '"payload":{"conclusion":"放弃"}，"reason":"r"，}'
    )
    receipt = handle_response(cjk, FULL_CTX)
    assert receipt.accepted and receipt.repaired


def test_single_quotes_nan_duplicate_and_truncation() -> None:
    single = (
        "{'schema_version':'research-action-v1','action':'stop',"
        "'payload':{'conclusion':'x'},'reason':'r'}"
    )
    _reject(single, code=Code.OUTPUT_NOT_JSON)

    nan = (
        '{"schema_version":"research-action-v1","action":"adjust_weights",'
        '"payload":{"weight_deltas":{"momentum_20":NaN}},"reason":"r"}'
    )
    _reject(nan, code=Code.OUTPUT_NOT_JSON)

    duplicate = (
        '{"schema_version":"research-action-v1","action":"stop","action":"stop",'
        '"payload":{"conclusion":"x"},"reason":"r"}'
    )
    _reject(duplicate, code=Code.OUTPUT_NOT_JSON)

    truncated = (
        '{"schema_version":"research-action-v1","action":"propose_factor",'
        '"payload":{"name":"x","hypothesis":"h","dsl":{'
    )
    _reject(truncated, code=Code.OUTPUT_TRUNCATED)


def test_envelope_fields_and_limits() -> None:
    extra = (
        '{"schema_version":"research-action-v1","campaign_id":"c1","action":"stop",'
        '"payload":{"conclusion":"x"},"reason":"r"}'
    )
    receipt = _reject(extra, code=Code.UNKNOWN_FIELD)
    assert receipt.path == "campaign_id"

    _reject(env("nope", {"x": 1}), code=Code.INVALID_VALUE)
    _reject(
        '{"action":"stop","payload":{"conclusion":"x"},"reason":"r"}',
        code=Code.SCHEMA_INVALID,
    )
    _reject(
        env("stop", {"conclusion": "x"}).replace("research-action-v1", "research-action-v2"),
        code=Code.INVALID_VALUE,
    )
    _reject(env("stop", {"conclusion": "x", "extra": 1}), code=Code.UNKNOWN_FIELD)

    deep_value: object = 1
    for _ in range(40):
        deep_value = [deep_value]
    _reject(
        env(
            "patch_config", {"ops": [{"op": "set", "path": "selection.top_n", "value": deep_value}]}
        ),
        code=Code.SCHEMA_INVALID,
    )

    _reject(env("stop", {"conclusion": "x" * (MAX_RESPONSE_BYTES + 1)}), code=Code.OUTPUT_TOO_LARGE)

    too_many_ops = [{"op": "set", "path": "selection.top_n", "value": index} for index in range(65)]
    _reject(env("patch_config", {"ops": too_many_ops}), code=Code.INVALID_VALUE)


# ---------------------------------------------------------------- 权限与语义


def test_patch_permissions_and_set_value() -> None:
    frozen = _reject(
        env("patch_config", {"ops": [{"op": "set", "path": "backtest.fee_rate", "value": 0.0003}]}),
        code=Code.FIELD_FROZEN,
    )
    assert frozen.retryable is False
    _reject(
        env("patch_config", {"ops": [{"op": "set", "path": "name", "value": "x"}]}),
        code=Code.FIELD_FROZEN,
    )
    _reject(
        env("patch_config", {"ops": [{"op": "set", "path": "strategy.foo", "value": 1}]}),
        code=Code.FIELD_FORBIDDEN,
    )
    _reject(
        env("patch_config", {"ops": [{"op": "set", "path": "selection.top_n"}]}),
        code=Code.SCHEMA_INVALID,
    )

    receipt = handle_response(
        env("patch_config", {"ops": [{"op": "set", "path": " selection.top_n ", "value": 40}]}),
        FULL_CTX,
    )
    assert receipt.accepted
    assert receipt.payload["ops"][0] == {"op": "set", "path": "selection.top_n", "value": 40}


def test_adjust_weights_semantics_and_normalization() -> None:
    _reject(
        env("adjust_weights", {"weight_deltas": {"nonexistent": 0.1}}),
        code=Code.FACTOR_NOT_IN_CONFIG,
    )
    _reject(
        env("adjust_weights", {"weight_deltas": {"momentum_20": -0.4}}),
        code=Code.WEIGHT_NON_POSITIVE,
    )
    _reject(
        env("adjust_weights", {"weight_deltas": {"momentum_20": True}}),
        code=Code.INVALID_VALUE,
    )
    _reject(
        env("adjust_weights", {"weight_deltas": {"momentum_20": "0.1"}}),
        code=Code.INVALID_VALUE,
    )

    raw = env("adjust_weights", {"weight_deltas": {"momentum_20": 0.1, "reversal_5": -0.05}})
    first = handle_response(raw, FULL_CTX)
    second = handle_response(raw, FULL_CTX)
    assert first.accepted and second.accepted
    assert first.spec_hash == second.spec_hash
    assert sum(first.payload["after"].values()) == pytest.approx(1.0, abs=1e-5)
    assert first.payload["before"]["momentum_20"] == pytest.approx(0.4)
    assert "_base_weights" not in first.payload


def test_dsl_semantics_ported_from_reference() -> None:
    deep = env(
        "propose_factor",
        {"name": "deep", "hypothesis": "h", "dsl": nested(10), "falsify_if": "ic<=0"},
    )
    _reject(deep, code=Code.DSL_TOO_DEEP)

    bad_window = env(
        "propose_factor",
        {
            "name": "w",
            "hypothesis": "h",
            "dsl": {"op": "ts_mean", "args": [{"field": "close"}, 300]},
            "falsify_if": "ic<=0",
        },
    )
    _reject(bad_window, code=Code.DSL_BAD_WINDOW)

    unknown_field = env(
        "propose_factor",
        {
            "name": "u",
            "hypothesis": "h",
            "dsl": {"op": "ts_mean", "args": [{"field": "pe_ttm_forecast"}, 20]},
            "falsify_if": "ic<=0",
        },
    )
    receipt = _reject(unknown_field, code=Code.FIELD_UNKNOWN)
    assert receipt.path == "payload.dsl.args.0.field"

    duplicate = env(
        "propose_factor",
        {
            "name": "dup",
            "hypothesis": "h",
            "dsl": {"op": "ts_mean", "args": [{"field": "close"}, 20]},
            "falsify_if": "ic<=0",
        },
    )
    _reject(duplicate, code=Code.DUPLICATE_FACTOR)

    unfalsifiable = env(
        "propose_factor",
        {
            "name": "nf",
            "hypothesis": "h",
            "dsl": {"op": "ts_std", "args": [{"field": "ret_20"}, 20]},
        },
    )
    _reject(unfalsifiable, code=Code.HYPOTHESIS_UNFALSIFIABLE)


def test_lookback_hash_stability_and_data_insufficient() -> None:
    dsl = {"op": "ts_mean", "args": [{"op": "ts_std", "args": [{"field": "close"}, 20]}, 60]}
    receipt = handle_response(
        env(
            "propose_factor",
            {"name": "nested", "hypothesis": "h", "dsl": dsl, "falsify_if": "ic<=0"},
        ),
        FULL_CTX,
    )
    assert receipt.accepted
    assert receipt.stats["lookback"] == 79

    int_payload = {
        "name": "t",
        "hypothesis": "h",
        "dsl": {"op": "ts_mean", "args": [{"field": "close"}, 30]},
        "falsify_if": "ic<=0",
    }
    float_payload = {
        **int_payload,
        "dsl": {"op": "ts_mean", "args": [{"field": "close"}, 30.0]},
    }
    a = handle_response(env("propose_factor", int_payload), FULL_CTX)
    b = handle_response(env("propose_factor", float_payload), FULL_CTX)
    assert a.accepted and b.accepted and a.spec_hash == b.spec_hash

    short_ctx = replace(FULL_CTX, available_history=30)
    _reject(
        env(
            "propose_factor",
            {
                "name": "long",
                "hypothesis": "h",
                "dsl": {"op": "ts_mean", "args": [{"field": "close"}, 120]},
                "falsify_if": "ic<=0",
            },
        ),
        short_ctx,
        code=Code.DATA_INSUFFICIENT,
    )

    assert spec_hash("stop", {"conclusion": "x"}) == spec_hash(ActionName.STOP, {"conclusion": "x"})


def test_same_payload_different_whitespace_same_hash() -> None:
    first = env("stop", {"conclusion": "x"})
    second = (
        '{ "reason" : "测试" , "action" : "stop" ,'
        ' "payload" : { "conclusion" : "x" } ,'
        ' "schema_version" : "research-action-v1" }'
    )
    a = handle_response(first, FULL_CTX)
    b = handle_response(second, FULL_CTX)
    assert a.accepted and b.accepted and a.spec_hash == b.spec_hash


# ---------------------------------------------------------------- 阶段开关


def test_stage1_enables_five_actions() -> None:
    payloads = {
        "patch_config": {"ops": [{"op": "set", "path": "selection.top_n", "value": 40}]},
        "propose_strategy": {"template": "momentum", "hypothesis": "动量延续"},
        "adjust_weights": {"weight_deltas": {"momentum_20": 0.05}},
        "request_diagnostics": {"trial_id": 7},
        "stop": {"conclusion": "无信号"},
    }
    for action, payload in payloads.items():
        receipt = handle_response(env(action, payload), STAGE1_CTX)
        assert receipt.accepted, (action, receipt)

    for action, payload in {
        "propose_factor": {
            "name": "x",
            "hypothesis": "h",
            "dsl": {"field": "close"},
            "falsify_if": "ic<=0",
        },
        "mutate_factor": {"parent_trial_id": 1, "dsl": {"field": "close"}, "mutation_reason": "r"},
        "drop_factor": {"factor_name": "momentum_20"},
    }.items():
        receipt = _reject(env(action, payload), STAGE1_CTX, code=Code.ACTION_DISABLED)
        assert receipt.retryable is False
        assert receipt.action == action
        # 即使 DSL 非法，阶段 1 也先报 ACTION_DISABLED，不进入语义校验
        assert receipt.path == "action"


def test_reason_truncation_flag() -> None:
    receipt = handle_response(env("stop", {"conclusion": "x"}, reason="长" * 2001), FULL_CTX)
    assert receipt.accepted and receipt.reason_truncated is True
    ok = handle_response(env("stop", {"conclusion": "x"}, reason="短"), FULL_CTX)
    assert ok.reason_truncated is False


# ---------------------------------------------------------------- 服务端信封


def test_server_envelope_consistency() -> None:
    envelope = ActionEnvelope(
        campaign_id=1,
        generation_id=2,
        idempotency_key="idem-0001",
        action=ActionName.STOP,
        payload={"conclusion": "x"},
    )
    assert check_envelope(envelope, campaign_id=1, generation_id=2) is envelope
    with pytest.raises(ActionError) as excinfo:
        check_envelope(envelope, campaign_id=1, generation_id=3)
    assert excinfo.value.code is Code.ENVELOPE_MISMATCH
    assert excinfo.value.path == "generation_id"
    with pytest.raises(ActionError) as excinfo:
        check_envelope(envelope, campaign_id=9, generation_id=2)
    assert excinfo.value.path == "campaign_id"

    with pytest.raises(ValidationError):
        ActionEnvelope(
            campaign_id=0,
            generation_id=2,
            idempotency_key="idem-0001",
            action=ActionName.STOP,
            payload={},
        )
