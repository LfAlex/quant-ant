"""研究动作协议的统一错误码。

每个码都能映射到《因子请求与解析.md》第 4 节与《落地设计》§5 的错误码对照表。
"""

from __future__ import annotations

from enum import StrEnum


class Code(StrEnum):
    # 输出形态
    OUTPUT_TRUNCATED = "OUTPUT_TRUNCATED"
    OUTPUT_NOT_JSON = "OUTPUT_NOT_JSON"
    OUTPUT_TOO_LARGE = "OUTPUT_TOO_LARGE"
    # 结构
    SCHEMA_INVALID = "SCHEMA_INVALID"
    UNKNOWN_FIELD = "UNKNOWN_FIELD"
    INVALID_VALUE = "INVALID_VALUE"
    ENVELOPE_MISMATCH = "ENVELOPE_MISMATCH"
    ACTION_DISABLED = "ACTION_DISABLED"
    # 权限
    FIELD_FORBIDDEN = "FIELD_FORBIDDEN"
    FIELD_FROZEN = "FIELD_FROZEN"
    # DSL
    DSL_TOO_LARGE = "DSL_TOO_LARGE"
    DSL_TOO_DEEP = "DSL_TOO_DEEP"
    DSL_BAD_WINDOW = "DSL_BAD_WINDOW"
    DSL_TOO_MANY_WINDOWS = "DSL_TOO_MANY_WINDOWS"
    DSL_FORBIDDEN_KEY = "DSL_FORBIDDEN_KEY"
    DSL_DIV_ZERO = "DSL_DIV_ZERO"
    OP_UNKNOWN = "OP_UNKNOWN"
    OP_ARITY = "OP_ARITY"
    FIELD_UNKNOWN = "FIELD_UNKNOWN"
    # 语义 / 环境
    DATA_INSUFFICIENT = "DATA_INSUFFICIENT"
    DUPLICATE_FACTOR = "DUPLICATE_FACTOR"
    HYPOTHESIS_UNFALSIFIABLE = "HYPOTHESIS_UNFALSIFIABLE"
    FACTOR_NOT_IN_CONFIG = "FACTOR_NOT_IN_CONFIG"
    WEIGHT_NON_POSITIVE = "WEIGHT_NON_POSITIVE"
    EXIT_RULE_MISSING = "EXIT_RULE_MISSING"


#: 越权、状态与语义无效不重试：重试只会浪费预算，改 prompt 也没用
NON_RETRYABLE: frozenset[Code] = frozenset(
    {
        Code.FIELD_FORBIDDEN,
        Code.FIELD_FROZEN,
        Code.DUPLICATE_FACTOR,
        Code.FACTOR_NOT_IN_CONFIG,
        Code.DATA_INSUFFICIENT,
        Code.ACTION_DISABLED,
        Code.ENVELOPE_MISMATCH,
    }
)


class ActionError(Exception):
    """解析链路上的统一异常；`path` 用点号定位到 JSON 位置。"""

    def __init__(
        self,
        code: Code,
        *,
        path: str | None = None,
        detail: object = None,
        retryable: bool | None = None,
    ) -> None:
        self.code = code
        self.path = path
        self.detail = detail if detail is not None else code.value
        self.retryable = (code not in NON_RETRYABLE) if retryable is None else retryable
        super().__init__(f"{code.value}: {self.detail}")

    def to_dict(self) -> dict:
        return {
            "code": self.code.value,
            "path": self.path,
            "detail": self.detail,
            "retryable": self.retryable,
        }

    def to_feedback(self) -> dict:
        """回传模型的修复提示：只给错误码、路径、允许值，不回原始 JSON。"""
        return {"code": self.code.value, "path": self.path, "detail": self.detail}
