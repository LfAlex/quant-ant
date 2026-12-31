"""票 104：受限因子 DSL —— 白名单、静态校验、保守回看与可执行编译。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from quant.factor.dsl import (
    FIELD_SOURCES,
    MAX_NODES,
    DslError,
    ast_lookback,
    available_fields,
    canonical,
    compile_expression,
    frames_from_factor_data,
    parse_expression,
    spec_hash,
    validate_ast,
)

INDEX = pd.date_range("2024-01-01", periods=5, freq="D")
SYMBOLS = ["A", "B"]


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        [[1, 10], [2, 20], [3, 30], [4, 40], [5, 50]],
        index=INDEX,
        columns=SYMBOLS,
        dtype=float,
    )


def _expect(code: str, func, *args, **kwargs) -> DslError:
    with pytest.raises(DslError) as excinfo:
        func(*args, **kwargs)
    assert excinfo.value.code == code
    return excinfo.value


def _nested(depth: int) -> dict:
    node: dict = {"field": "close"}
    for _ in range(depth):
        node = {"op": "abs", "args": [node]}
    return node


def _binary(depth: int) -> dict:
    if depth == 1:
        return {"field": "close"}
    child = _binary(depth - 1)
    return {"op": "add", "args": [child, child]}


def _fold(nodes: list[dict]) -> dict:
    while len(nodes) > 1:
        merged = [
            {"op": "add", "args": [nodes[i], nodes[i + 1]]} for i in range(0, len(nodes) - 1, 2)
        ]
        if len(nodes) % 2:
            merged.append(nodes[-1])
        nodes = merged
    return nodes[0]


def test_stats_and_conservative_lookback() -> None:
    ast = {"op": "ts_mean", "args": [{"op": "ts_std", "args": [{"field": "close"}, 20]}, 60]}
    stats = validate_ast(ast)
    assert stats.nodes == 3
    assert stats.depth == 3
    assert stats.windows == (20, 60)
    assert stats.lookback == 79
    assert ast_lookback(ast) == 79
    # 30.0 与 30 是同一个窗口
    assert ast_lookback({"op": "ts_mean", "args": [{"field": "close"}, 30.0]}) == 30
    # delay/delta/pct_change 需要 w 天历史，比统计窗口多 1 天
    assert ast_lookback({"op": "ts_delay", "args": [{"field": "close"}, 5]}) == 6
    assert ast_lookback({"op": "ts_delta", "args": [{"field": "close"}, 5]}) == 6
    assert ast_lookback({"op": "ts_pct_change", "args": [{"field": "close"}, 5]}) == 6
    # 条件/截面算子不增加回看
    assert ast_lookback({"op": "rank", "args": [{"field": "close"}]}) == 1
    ranked_then_mean = {"op": "ts_mean", "args": [{"op": "rank", "args": [{"field": "close"}]}, 5]}
    assert ast_lookback(ranked_then_mean) == 5


def test_depth_node_and_window_limits() -> None:
    validate_ast(_nested(7))  # 深度恰为 8
    _expect("DSL_TOO_DEEP", validate_ast, _nested(8))

    assert validate_ast(_binary(6)).nodes == 63 < MAX_NODES
    _expect("DSL_TOO_LARGE", validate_ast, _binary(7))

    _expect(
        "DSL_BAD_WINDOW",
        validate_ast,
        {"op": "ts_mean", "args": [{"field": "close"}, 300]},
    )
    _expect(
        "DSL_BAD_WINDOW",
        validate_ast,
        {"op": "ts_mean", "args": [{"field": "close"}, 1]},
    )
    _expect(
        "INVALID_VALUE",
        validate_ast,
        {"op": "ts_mean", "args": [{"field": "close"}, "20"]},
    )
    _expect(
        "INVALID_VALUE",
        validate_ast,
        {"op": "ts_mean", "args": [{"field": "close"}, 20.5]},
    )
    _expect(
        "INVALID_VALUE",
        validate_ast,
        {"op": "ts_mean", "args": [{"field": "close"}, True]},
    )
    for window in (2, 250):
        validate_ast({"op": "ts_mean", "args": [{"field": "close"}, window]})

    nine = _fold([{"op": "ts_mean", "args": [{"field": "close"}, 2 + i]} for i in range(9)])
    _expect("DSL_TOO_MANY_WINDOWS", validate_ast, nine)


def test_field_whitelist_and_injection_rejection() -> None:
    _expect("FIELD_UNKNOWN", validate_ast, {"field": "future_return"})
    for name in (
        "__class__",
        "_close",
        "close; DROP TABLE strategy_config",
        "close.drop(columns=[])",
        "close.__dict__",
        "Close",
        "1close",
        "",
    ):
        _expect("INVALID_VALUE", validate_ast, {"field": name})
    # 调用方可以注入注册字段
    validate_ast({"field": "ai_custom"}, fields=available_fields() | {"ai_custom"})


def test_forbidden_keys_and_operator_guards() -> None:
    for key in ("code", "expr", "import", "eval", "exec", "path", "lambda", "system"):
        _expect(
            "DSL_FORBIDDEN_KEY",
            validate_ast,
            {"op": "abs", "args": [{"field": "close"}], key: 1},
        )
        _expect(
            "DSL_FORBIDDEN_KEY",
            validate_ast,
            {"field": "close", key: None},
        )
    _expect("DSL_FORBIDDEN_KEY", validate_ast, {"op": "__import__", "args": []} | {"__class__": 1})

    _expect("OP_UNKNOWN", validate_ast, {"op": "eval", "args": [{"field": "close"}]})
    _expect(
        "OP_UNKNOWN",
        validate_ast,
        {"op": "power", "args": [{"field": "close"}, {"field": "close"}]},
    )
    _expect(
        "OP_UNKNOWN",
        validate_ast,
        {"op": "ts_std", "args": [{"field": "close"}, 20]},
        ops={"ts_mean"},
    )
    _expect("OP_ARITY", validate_ast, {"op": "ts_mean", "args": [{"field": "close"}]})
    _expect(
        "OP_ARITY",
        validate_ast,
        {"op": "ts_mean", "args": [{"field": "close"}, 20, 1]},
    )
    _expect(
        "INVALID_VALUE",
        validate_ast,
        {"op": "ts_mean", "args": [{"field": "close"}, {"field": "close"}]},
    )
    _expect(
        "SCHEMA_INVALID",
        validate_ast,
        {"op": "abs", "args": [{"field": "close"}], "group": "industry"},
    )
    _expect("SCHEMA_INVALID", validate_ast, {"args": [{"field": "close"}]})

    _expect(
        "INVALID_VALUE",
        validate_ast,
        {"op": "winsorize", "args": [{"field": "close"}, 0.5]},
    )
    for k in (1, 5, 2.5):
        validate_ast({"op": "winsorize", "args": [{"field": "close"}, k]})


def test_div_zero_and_error_retryability() -> None:
    _expect("DSL_DIV_ZERO", validate_ast, {"op": "div", "args": [{"field": "close"}, 0]})
    _expect("DSL_DIV_ZERO", validate_ast, {"op": "div", "args": [{"field": "close"}, 0.0]})
    validate_ast({"op": "div", "args": [{"field": "close"}, {"field": "volume"}]})

    unknown = _expect("FIELD_UNKNOWN", validate_ast, {"field": "future_return"})
    assert unknown.retryable is True
    honest = _expect("DSL_TOO_DEEP", validate_ast, _nested(8))
    assert honest.retryable is True
    assert honest.to_dict()["code"] == "DSL_TOO_DEEP"


def test_parse_expression_rejects_bad_json() -> None:
    payload = json.dumps({"op": "abs", "args": [{"field": "close"}]})
    assert parse_expression(payload) == {"op": "abs", "args": [{"field": "close"}]}
    _expect(
        "SCHEMA_INVALID",
        parse_expression,
        '{"op": "abs", "args": [{"field": "close"}], "op": "neg"}',
    )
    _expect(
        "SCHEMA_INVALID",
        parse_expression,
        '{"op": "abs", "args": [{"field": "close"}], "k": NaN}',
    )
    _expect("SCHEMA_INVALID", parse_expression, '[{"field": "close"}]')
    _expect(
        "SCHEMA_INVALID",
        parse_expression,
        {"op": "ts_mean", "args": [{"field": "close"}, float("nan")]},
    )


def test_canonical_and_spec_hash_ignore_float_and_key_order() -> None:
    left = {"op": "ts_mean", "args": [{"field": "close"}, 30]}
    right = {"args": [{"field": "close"}, 30.0], "op": "ts_mean"}
    assert canonical(left) == canonical(right)
    assert spec_hash(left) == spec_hash(right)
    assert spec_hash(left) != spec_hash({**left, "args": [{"field": "close"}, 31]})

    compiled = compile_expression(right)
    assert compiled.spec_hash == spec_hash(left)
    assert compiled.canonical == canonical(left)
    payload = compiled.to_dict()
    assert payload["version"] == "factor-dsl-v1"
    assert payload["lookback"] == 30
    assert payload["windows"] == [30]
    assert payload["ast"] == left


def test_evaluate_time_series_and_cross_section() -> None:
    frames = {"close": _frame()}

    mean = compile_expression({"op": "ts_mean", "args": [{"field": "close"}, 2]})
    out = mean.evaluate(frames)
    assert np.isnan(out.iloc[0]).all()
    assert out.iloc[-1].tolist() == pytest.approx([4.5, 45.0])

    delay = compile_expression({"op": "ts_delay", "args": [{"field": "close"}, 2]})
    out = delay.evaluate(frames)
    assert out.iloc[-1].tolist() == pytest.approx([3.0, 30.0])

    half = compile_expression(
        {
            "op": "div",
            "args": [
                {"field": "close"},
                {"op": "add", "args": [{"field": "close"}, {"field": "close"}]},
            ],
        }
    )
    assert half.evaluate(frames).iloc[-1].tolist() == pytest.approx([0.5, 0.5])

    ranked = compile_expression({"op": "rank", "args": [{"field": "close"}]})
    assert ranked.evaluate(frames).iloc[-1].tolist() == pytest.approx([0.5, 1.0])

    z = compile_expression({"op": "zscore", "args": [{"field": "close"}]})
    assert z.evaluate(frames).iloc[-1].tolist() == pytest.approx([-0.70710678, 0.70710678])

    decayed = compile_expression({"op": "decay_linear", "args": [{"field": "close"}, 3]})
    out = decayed.evaluate(frames)
    assert out.iloc[-1].tolist() == pytest.approx([13 / 3, 130 / 3])

    corr = compile_expression(
        {
            "op": "ts_corr",
            "args": [{"field": "close"}, {"field": "close"}, 3],
        }
    )
    assert corr.evaluate(frames).iloc[-1].tolist() == pytest.approx([1.0, 1.0])


def test_evaluate_winsorize_and_industry_neutralize() -> None:
    frames = {"close": _frame()}
    wide = pd.DataFrame(
        [[0.0, 1.0, 100.0]],
        index=INDEX[-1:],
        columns=["A", "B", "C"],
    )
    clipped = compile_expression({"op": "winsorize", "args": [{"field": "close"}, 1.0]}).evaluate(
        {"close": wide}
    )
    row = wide.iloc[-1]
    median = row.median()
    mad = (row - median).abs().median()
    upper = median + 1.4826 * mad
    assert clipped.iloc[-1]["C"] == pytest.approx(upper)
    assert clipped.iloc[-1]["B"] == pytest.approx(1.0)

    neutral = compile_expression({"op": "neutralize_industry", "args": [{"field": "close"}]})
    same = neutral.evaluate(frames, industry={"A": "x", "B": "x"})
    assert same.iloc[-1].tolist() == pytest.approx([-22.5, 22.5])
    split = neutral.evaluate(frames, industry={"A": "x", "B": "y"})
    assert split.iloc[-1].tolist() == pytest.approx([0.0, 0.0])
    _expect("INVALID_VALUE", neutral.evaluate, frames, industry={"A": "x"})
    _expect("INVALID_VALUE", neutral.evaluate, frames)


def test_evaluate_missing_panel_and_factor_data_bridge() -> None:
    expr = compile_expression({"op": "abs", "args": [{"field": "volume"}]})
    _expect("FIELD_UNKNOWN", expr.evaluate, {"close": _frame()})

    nested = SimpleNamespace(hfq_close=_frame(), volume=_frame())
    frames = frames_from_factor_data(nested)
    assert set(frames) == {"close", "volume"}
    assert expr.evaluate({"volume": _frame()}).iloc[-1].tolist() == pytest.approx([5.0, 50.0])
    assert FIELD_SOURCES["close"] == "hfq_close"
