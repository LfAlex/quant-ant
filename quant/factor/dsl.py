"""受限因子表达式 DSL：静态校验、保守回看估计、规范化哈希与可执行编译。

模型输出是不可信输入。这里只接受声明式 JSON AST（字段引用 + 算子调用），
不解析 Python/字符串表达式，不做任何 `eval/exec/import`；所有判断都在静态阶段完成。
错误码与本项目《因子请求与解析.md》§4 的 DSL 表一致。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

import pandas as pd

#: 算子签名：expr=子节点，window=整数窗口，k=常数倍数
OP_SIGNATURES: dict[str, tuple[str, ...]] = {
    "ts_mean": ("expr", "window"),
    "ts_std": ("expr", "window"),
    "ts_sum": ("expr", "window"),
    "ts_min": ("expr", "window"),
    "ts_max": ("expr", "window"),
    "ts_rank": ("expr", "window"),
    "ts_delay": ("expr", "window"),
    "ts_delta": ("expr", "window"),
    "ts_pct_change": ("expr", "window"),
    "decay_linear": ("expr", "window"),
    "ts_corr": ("expr", "expr", "window"),
    "ts_cov": ("expr", "expr", "window"),
    "rank": ("expr",),
    "zscore": ("expr",),
    "neutralize_industry": ("expr",),
    "winsorize": ("expr", "k"),
    "add": ("expr", "expr"),
    "sub": ("expr", "expr"),
    "mul": ("expr", "expr"),
    "div": ("expr", "expr"),
    "neg": ("expr",),
    "abs": ("expr",),
    "log1p": ("expr",),
    "sign": ("expr",),
}

#: 字段 → FactorData 属性；新增行情/财务面板时在此登记。
FIELD_SOURCES: dict[str, str] = {
    "open": "hfq_open",
    "high": "hfq_high",
    "low": "hfq_low",
    "close": "hfq_close",
    "raw_open": "raw_open",
    "raw_high": "raw_high",
    "raw_low": "raw_low",
    "raw_close": "raw_close",
    "volume": "volume",
    "amount": "amount",
    "turnover": "turnover_rate",
    "pe_ttm": "pe_ttm",
    "pb": "pb",
    "roe": "roe",
    "profit_yoy": "profit_yoy",
    "circ_mv": "circ_mv",
    "margin_bal": "margin_bal",
    "lhb_net": "lhb_net",
    "main_net_flow": "main_net_flow",
}

MAX_NODES = 64
MAX_DEPTH = 8
MIN_WINDOW = 2
MAX_WINDOW = 250
MAX_WINDOWS = 8
MAX_ARGS = 3
MIN_WINSORIZE_K = 1.0
MAX_WINSORIZE_K = 5.0
DSL_VERSION = "factor-dsl-v1"
#: 任何键名出现即拒绝：JSON AST 里没有合法用途，都是代码/路径注入的残迹。
FORBIDDEN_KEYS = frozenset(
    {
        "code",
        "expr",
        "import",
        "__import__",
        "__class__",
        "__globals__",
        "__builtins__",
        "path",
        "eval",
        "exec",
        "system",
        "lambda",
    }
)
_FIELD_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


class DslError(ValueError):
    """DSL 静态校验失败；`path` 定位到 AST 内位置，便于回传模型定向修复。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        path: str | None = None,
        detail: Any = None,
    ) -> None:
        self.code = code
        self.message = message
        self.path = path
        self.detail = detail if detail is not None else message
        # 《因子请求与解析》§4：DSL 错误都可以回传模型定向修复。
        self.retryable = True
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "path": self.path,
            "message": self.message,
            "retryable": self.retryable,
        }

    def to_feedback(self) -> dict[str, Any]:
        return {"code": self.code, "path": self.path, "detail": self.detail}


@dataclass(frozen=True)
class AstStats:
    nodes: int
    depth: int
    windows: tuple[int, ...]
    lookback: int


def available_fields() -> frozenset[str]:
    """默认可用字段：行情/财务面板 + 调用方另行注入的注册字段。"""
    return frozenset(FIELD_SOURCES)


def _reject_constant(value: str) -> Any:
    raise ValueError(f"illegal constant {value}")


def _no_duplicate(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"duplicate key {key}")
        seen[key] = value
    return seen


def parse_expression(payload: str | Mapping[str, Any]) -> dict[str, Any]:
    """解析 JSON 文本或映射为 AST；拒绝 NaN/Infinity、重复键与非对象顶层。"""
    if isinstance(payload, str):
        try:
            data = json.loads(
                payload,
                parse_constant=_reject_constant,
                object_pairs_hook=_no_duplicate,
            )
        except ValueError as exc:
            raise DslError("SCHEMA_INVALID", f"DSL 不是合法 JSON：{exc}", path="dsl") from exc
    else:
        data = payload
    if not isinstance(data, Mapping):
        raise DslError("SCHEMA_INVALID", "AST 顶层必须是 JSON 对象", path="dsl")
    try:
        return json.loads(json.dumps(dict(data), ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise DslError("SCHEMA_INVALID", f"AST 含不可序列化取值：{exc}", path="dsl") from exc


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_int(value: Any) -> int | None:
    """30.0 与 30 视为同一个窗口——模型经常这么写，没必要报错。"""
    if _is_int(value):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _check_field_name(name: Any, path: str) -> str:
    if not isinstance(name, str):
        raise DslError("INVALID_VALUE", "字段名必须是字符串", path=path)
    if not name or not _FIELD_PATTERN.match(name):
        raise DslError(
            "INVALID_VALUE",
            f"字段名 {name!r} 非法：只允许小写字母/数字/下划线且不以数字或下划线开头",
            path=path,
        )
    return name


def _window(value: Any, op: str, path: str) -> int:
    window = _as_int(value)
    if window is None:
        raise DslError("INVALID_VALUE", f"{op} 的窗口必须是整数", path=path)
    if not (MIN_WINDOW <= window <= MAX_WINDOW):
        raise DslError(
            "DSL_BAD_WINDOW",
            f"窗口须在 {MIN_WINDOW}-{MAX_WINDOW}，收到 {window}",
            path=path,
        )
    return window


def validate_ast(
    ast: Any,
    *,
    fields: Iterable[str] | None = None,
    ops: Iterable[str] | None = None,
) -> AstStats:
    """校验 AST 并返回统计量；任一违规抛 `DslError`。

    `fields` 缺省时使用行情/财务面板白名单；调用方可传入注册因子字段扩展。
    """
    field_set = set(fields) if fields is not None else set(FIELD_SOURCES)
    op_set = set(ops) if ops is not None else None

    nodes = 0
    windows: list[int] = []
    max_depth = 0

    def walk(node: Any, depth: int, path: str) -> int:
        nonlocal nodes, max_depth
        if depth > MAX_DEPTH:
            raise DslError("DSL_TOO_DEEP", f"嵌套深度超过 {MAX_DEPTH}", path=path)
        nodes += 1
        if nodes > MAX_NODES:
            raise DslError("DSL_TOO_LARGE", f"节点数超过 {MAX_NODES}", path=path)
        max_depth = max(max_depth, depth)

        if not isinstance(node, dict):
            raise DslError("SCHEMA_INVALID", "AST 节点必须是 JSON 对象", path=path)
        for key in node:
            if key in FORBIDDEN_KEYS:
                raise DslError("DSL_FORBIDDEN_KEY", f"禁止的键 {key}", path=f"{path}.{key}")

        if set(node) == {"field"}:
            name = _check_field_name(node["field"], f"{path}.field")
            if name not in field_set:
                raise DslError(
                    "FIELD_UNKNOWN",
                    f"未知字段 {name}",
                    path=f"{path}.field",
                    detail={"field": name, "allowed": sorted(field_set)},
                )
            return 1

        if "op" not in node:
            raise DslError("SCHEMA_INVALID", "节点必须含 field 或 op", path=path)
        extra = set(node) - {"op", "args"}
        if extra:
            raise DslError(
                "SCHEMA_INVALID",
                f"算子节点只允许 op / args，多出 {sorted(extra)}",
                path=path,
            )

        op = node["op"]
        signature = OP_SIGNATURES.get(op) if isinstance(op, str) else None
        if signature is None:
            raise DslError("OP_UNKNOWN", f"未知算子 {op}", path=f"{path}.op")
        if op_set is not None and op not in op_set:
            raise DslError("OP_UNKNOWN", f"算子 {op} 未开放", path=f"{path}.op")

        args = node.get("args")
        if not isinstance(args, list) or len(args) != len(signature):
            raise DslError(
                "OP_ARITY",
                f"{op} 需要 {len(signature)} 个参数",
                path=f"{path}.args",
                detail={"op": op, "signature": list(signature)},
            )
        if len(signature) > MAX_ARGS:
            raise DslError(
                "INVALID_VALUE",
                f"算子 {op} 参数数超过 {MAX_ARGS}",
                path=f"{path}.args",
            )

        if op == "div" and _is_num(args[1]) and float(args[1]) == 0.0:
            raise DslError("DSL_DIV_ZERO", "除数不能为 0", path=f"{path}.args.1")

        lookbacks: list[int] = []
        for index, (spec, arg) in enumerate(zip(signature, args, strict=True)):
            arg_path = f"{path}.args.{index}"
            if spec == "expr":
                if not isinstance(arg, dict):
                    raise DslError(
                        "SCHEMA_INVALID", f"{op} 的参数 {index} 必须是 AST 节点", path=arg_path
                    )
                lookbacks.append(walk(arg, depth + 1, arg_path))
            elif spec == "window":
                window = _window(arg, op, arg_path)
                windows.append(window)
                if len(windows) > MAX_WINDOWS:
                    raise DslError(
                        "DSL_TOO_MANY_WINDOWS",
                        f"窗口数超过 {MAX_WINDOWS}",
                        path=arg_path,
                    )
            elif spec == "k" and (
                not _is_num(arg) or not (MIN_WINSORIZE_K <= float(arg) <= MAX_WINSORIZE_K)
            ):
                raise DslError(
                    "INVALID_VALUE",
                    f"winsorize 的 k 须在 {MIN_WINSORIZE_K:g}-{MAX_WINSORIZE_K:g}",
                    path=arg_path,
                )

        base = max(lookbacks) if lookbacks else 1
        if "window" in signature:
            window = _as_int(args[signature.index("window")])
            assert window is not None  # 上一轮已校验
            # 保守估计：嵌套窗口相加。ts_mean(ts_std(close,20),60) 真实回看 79 天；
            # delay/delta/pct_change 额外用掉 w 天，比统计窗口多 1 天。
            base += window if op in ("ts_delay", "ts_delta", "ts_pct_change") else window - 1
        return base

    lookback = walk(ast, 1, "dsl")
    return AstStats(
        nodes=nodes,
        depth=max_depth,
        windows=tuple(windows),
        lookback=lookback,
    )


def ast_lookback(ast: Any, **kwargs: Any) -> int:
    """只要回看天数时的便捷入口。"""
    return validate_ast(ast, **kwargs).lookback


def _canon(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: _canon(value) for key, value in sorted(node.items())}
    if isinstance(node, list):
        return [_canon(value) for value in node]
    if isinstance(node, float) and node.is_integer():
        return int(node)
    return node


def canonical(ast: Any) -> str:
    """规范化字符串，用于去重与比对；30 与 30.0 归一为同一个值。"""
    return json.dumps(_canon(ast), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_ast(ast: Any) -> dict[str, Any]:
    return json.loads(canonical(ast))


def spec_hash(ast: Any) -> str:
    """规范化 AST 的内容哈希；浮点/键序差异不影响结果。"""
    payload = json.dumps(
        {"version": DSL_VERSION, "ast": _canon(ast)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _frame(frames: Mapping[str, pd.DataFrame], name: str) -> pd.DataFrame:
    frame = frames.get(name)
    if frame is None:
        raise DslError("FIELD_UNKNOWN", f"执行时缺少字段面板 {name}", path=f"field:{name}")
    return frame


def _decay_linear(frame: pd.DataFrame, window: int) -> pd.DataFrame:
    import numpy as np

    weights = np.arange(1, window + 1, dtype=float)
    weights /= weights.sum()
    return cast(
        pd.DataFrame,
        frame.rolling(window).apply(lambda values: float(np.dot(values, weights)), raw=True),
    )


def _ts_rank(frame: pd.DataFrame, window: int) -> pd.DataFrame:
    def last_rank(values: Any) -> float:
        return float(pd.Series(values).rank(pct=True).iloc[-1])

    return cast(pd.DataFrame, frame.rolling(window).apply(last_rank, raw=True))


def _zscore(frame: pd.DataFrame) -> pd.DataFrame:
    mean = frame.mean(axis=1)
    std = frame.std(axis=1)
    return frame.sub(mean, axis=0).div(std, axis=0).replace([math.inf, -math.inf], math.nan)


def _winsorize(frame: pd.DataFrame, k: float) -> pd.DataFrame:
    median = frame.median(axis=1)
    mad = frame.sub(median, axis=0).abs().median(axis=1)
    scale = 1.4826 * mad
    return frame.clip(lower=median - k * scale, upper=median + k * scale, axis=0)


def _neutralize_industry(frame: pd.DataFrame, industry: Mapping[str, str] | None) -> pd.DataFrame:
    if not industry:
        raise DslError(
            "INVALID_VALUE", "neutralize_industry 需要行业映射", path="op:neutralize_industry"
        )
    missing = [str(column) for column in frame.columns if str(column) not in industry]
    if missing:
        raise DslError(
            "INVALID_VALUE",
            f"行业映射缺少标的 {missing[:5]}",
            path="op:neutralize_industry",
            detail={"missing": missing[:20]},
        )
    groups = pd.Series({str(column): industry[str(column)] for column in frame.columns})
    group_mean = frame.T.groupby(groups).transform("mean").T
    return frame - group_mean


def _build(
    node: dict[str, Any],
) -> Callable[[Mapping[str, pd.DataFrame], Mapping[str, str] | None], pd.DataFrame]:
    if set(node) == {"field"}:
        name = node["field"]

        def field_node(frames: Mapping[str, pd.DataFrame], industry: Mapping[str, str] | None):
            return _frame(frames, name)

        return field_node

    op = node["op"]
    args = node["args"]
    children = [
        _build(arg) for spec, arg in zip(OP_SIGNATURES[op], args, strict=True) if spec == "expr"
    ]
    op_signature = OP_SIGNATURES[op]
    window = _as_int(args[op_signature.index("window")]) if "window" in op_signature else None

    def op_node(frames: Mapping[str, pd.DataFrame], industry: Mapping[str, str] | None):
        values = [child(frames, industry) for child in children]
        first = values[0]
        if window is not None:
            if op == "ts_mean":
                return first.rolling(window).mean()
            if op == "ts_std":
                return first.rolling(window).std()
            if op == "ts_sum":
                return first.rolling(window).sum()
            if op == "ts_min":
                return first.rolling(window).min()
            if op == "ts_max":
                return first.rolling(window).max()
            if op == "ts_rank":
                return _ts_rank(first, window)
            if op == "ts_delay":
                return first.shift(window)
            if op == "ts_delta":
                return first.diff(window)
            if op == "ts_pct_change":
                return first.pct_change(window, fill_method=None)
            if op == "decay_linear":
                return _decay_linear(first, window)
            if op == "ts_corr":
                return first.rolling(window).corr(values[1])
            if op == "ts_cov":
                return first.rolling(window).cov(values[1])
        if op == "rank":
            return first.rank(axis=1, pct=True)
        if op == "zscore":
            return _zscore(first)
        if op == "neutralize_industry":
            return _neutralize_industry(first, industry)
        if op == "winsorize":
            k = float(args[1])
            return _winsorize(first, k)
        if op == "add":
            return first + values[1]
        if op == "sub":
            return first - values[1]
        if op == "mul":
            return first * values[1]
        if op == "div":
            return first / values[1]
        if op == "neg":
            return -first
        if op == "abs":
            return first.abs()
        if op == "log1p":
            return first.apply(lambda column: column.map(math.log1p))
        if op == "sign":
            return first.apply(lambda column: column.map(lambda value: math.copysign(1, value)))
        raise DslError("OP_UNKNOWN", f"未知算子 {op}", path="op")

    return op_node


@dataclass(frozen=True)
class CompiledExpression:
    """校验通过、可序列化并可执行的表达式；执行函数不参与比较/序列化。"""

    ast: Mapping[str, Any]
    canonical: str
    spec_hash: str
    stats: AstStats
    _fn: Callable[..., pd.DataFrame] = field(compare=False, repr=False)

    @property
    def lookback(self) -> int:
        return self.stats.lookback

    @property
    def nodes(self) -> int:
        return self.stats.nodes

    @property
    def depth(self) -> int:
        return self.stats.depth

    @property
    def windows(self) -> tuple[int, ...]:
        return self.stats.windows

    def evaluate(
        self,
        frames: Mapping[str, pd.DataFrame],
        *,
        industry: Mapping[str, str] | None = None,
    ) -> pd.DataFrame:
        return self._fn(frames, industry)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": DSL_VERSION,
            "ast": canonical_ast(self.ast),
            "canonical": self.canonical,
            "spec_hash": self.spec_hash,
            "lookback": self.stats.lookback,
            "nodes": self.stats.nodes,
            "depth": self.stats.depth,
            "windows": list(self.stats.windows),
        }


def compile_expression(
    ast: Any,
    *,
    fields: Iterable[str] | None = None,
    ops: Iterable[str] | None = None,
) -> CompiledExpression:
    """静态校验后编译为可执行表达式；编译产物只依赖 pandas 面板。"""
    stats = validate_ast(ast, fields=fields, ops=ops)
    canonical_map = canonical_ast(ast)
    return CompiledExpression(
        ast=canonical_map,
        canonical=canonical(ast),
        spec_hash=spec_hash(ast),
        stats=stats,
        _fn=_build(canonical_map),
    )


def frames_from_factor_data(data: Any) -> dict[str, pd.DataFrame]:
    """把 `FactorData` 的行情/财务面板按 DSL 字段名取出（鸭子类型，避免循环依赖）。"""
    frames: dict[str, pd.DataFrame] = {}
    for name, attr in FIELD_SOURCES.items():
        panel = getattr(data, attr, None)
        if isinstance(panel, pd.DataFrame):
            frames[name] = panel
    return frames
