"""LLM 解释（票 41）：只读展示层，永不进入信号或下单路径。"""

from quant.llm.explainer import (
    DISCLAIMER,
    EXPLAIN_KINDS,
    Explainer,
    Explanation,
)

__all__ = ["DISCLAIMER", "EXPLAIN_KINDS", "Explanation", "Explainer"]
