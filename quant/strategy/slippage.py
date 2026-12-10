"""滑点三档敏感性报告（手册 §35.4）。

同一策略在低/中/高三档固定 bps 滑点下重跑，输出绩效对比行；
回测底座本身已支持参与率上限与冲击成本，本报告只做参数敏感性。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

DEFAULT_SLIPPAGE_TIERS: tuple[tuple[str, float], ...] = (
    ("low", 0.0005),
    ("mid", 0.001),
    ("high", 0.002),
)


def build_slippage_report(
    run: Callable[[float], Any],
    tiers: Sequence[tuple[str, float]] = DEFAULT_SLIPPAGE_TIERS,
) -> list[dict[str, Any]]:
    """按档位调用 run(slippage) 并汇总关键绩效指标。"""
    if not tiers:
        raise ValueError("tiers 不能为空")
    rows: list[dict[str, Any]] = []
    for name, slippage in tiers:
        if slippage < 0:
            raise ValueError(f"滑点不能为负：{name}={slippage}")
        result = run(slippage)
        payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
        metrics = payload.get("metrics", payload)
        rows.append(
            {
                "tier": name,
                "slippage": slippage,
                "final_nav": payload.get("final_nav", metrics.get("final_nav")),
                "total_return": metrics.get("total_return"),
                "max_drawdown": metrics.get("max_drawdown"),
                "sharpe_ratio": metrics.get("sharpe_ratio"),
                "n_trades": metrics.get("n_trades", len(payload.get("trades", []))),
            }
        )
    return rows
