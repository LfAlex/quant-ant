"""战法参数单一来源（手册 §35.6）。

手册正文散落的阈值统一收敛到本模块；策略 JSON 只引用参数键名或给覆盖值，
加载时校验未知键、缺省时回落到本表默认值。改阈值只改这一处。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ParamSpec:
    value: float | int
    unit: str
    description: str
    source: str


PARAMS: dict[str, ParamSpec] = {
    "rps_threshold": ParamSpec(85, "分", "强度突破 RPS 阈值", "§5/§35.6"),
    "rps_s19": ParamSpec(80, "分", "S19 回踩所需 RPS120 阈值", "S19/§35.6"),
    "kv_expand": ParamSpec(1.5, "倍", "放量阈值", "§7"),
    "kv_shrink": ParamSpec(0.8, "倍", "缩量阈值", "§7"),
    "kv_flat": ParamSpec(0.7, "倍", "温和缩量阈值", "§7"),
    "bw_compress": ParamSpec(0.12, "比例", "布林带宽压缩阈值（S20 入场）", "§6/S20"),
    "bw_compress_extreme": ParamSpec(0.10, "比例", "极度压缩阈值", "§6"),
    "emo_gate_low": ParamSpec(40, "分", "情绪冰点", "§8"),
    "emo_gate_high": ParamSpec(55, "分", "情绪门控下限", "§8/S13"),
    "emo_overheat": ParamSpec(85, "分", "情绪过热", "§8/S13"),
    "atr_stop_m_short": ParamSpec(1.5, "ATR", "短线 ATR 止损倍数", "§11"),
    "atr_stop_m_swing": ParamSpec(2.5, "ATR", "波段 ATR 止损倍数", "§11"),
    "beta_structure": ParamSpec(0.4, "ATR", "结构止损缓冲系数（0.3—0.5）", "§11"),
    "box_window": ParamSpec(60, "交易日", "箱体窗口", "§9/S20"),
    "box_tol_atr": ParamSpec(0.5, "ATR", "箱体触及容差", "§9/S20"),
    "box_gap_days": ParamSpec(5, "交易日", "箱体相邻触及最小间隔", "§9"),
    "swing_k": ParamSpec(2, "根", "摆动点左右 K 线数", "§9"),
    "div_area_ratio": ParamSpec(0.8, "比例", "背驰面积比", "§3"),
    "div_area_ratio_s33": ParamSpec(0.7, "比例", "S33 背离面积比", "S33"),
    "d_max_short": ParamSpec(0.10, "比例", "短线单日 ATR/价格上限", "§11"),
    "d_max_swing": ParamSpec(0.15, "比例", "波段单日 ATR/价格上限", "§11"),
    "d_max_long": ParamSpec(0.20, "比例", "长线单日 ATR/价格上限", "§11"),
    "reentry_cooldown": ParamSpec(5, "交易日", "平仓后同标的冷却", "§35.1"),
    "max_new_positions_per_day": ParamSpec(3, "笔", "单日新开仓上限（3—5）", "§35.2"),
    "theme_risk_cap": ParamSpec(0.30, "比例", "同一题材初始风险上限", "§35.2"),
    "portfolio_risk_daily": ParamSpec(0.02, "比例", "每日新增初始风险上限", "§35.2"),
    "portfolio_risk_total": ParamSpec(0.06, "比例", "持仓初始风险上限", "§35.2"),
    "min_qty": ParamSpec(100, "股", "最小交易单位", "§13"),
}


def param_keys() -> tuple[str, ...]:
    return tuple(PARAMS)


def param_specs() -> list[dict[str, Any]]:
    """参数中心的可序列化清单，供 API/前端展示。"""
    return [
        {
            "key": key,
            "value": spec.value,
            "unit": spec.unit,
            "description": spec.description,
            "source": spec.source,
        }
        for key, spec in PARAMS.items()
    ]


def unknown_params(overrides: Mapping[str, Any] | None) -> list[str]:
    if not overrides:
        return []
    return sorted(str(key) for key in overrides if key not in PARAMS)


def resolve_params(overrides: Mapping[str, Any] | None = None) -> dict[str, float | int]:
    """默认值 + 配置覆盖；未知键报错，None 视为缺省。"""
    unknown = unknown_params(overrides)
    if unknown:
        raise ValueError(f"未知战法参数 {unknown}，可用参数：{list(PARAMS)}")
    resolved: dict[str, float | int] = {key: spec.value for key, spec in PARAMS.items()}
    for key, value in (overrides or {}).items():
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"参数 {key!r} 必须是数值，收到 {value!r}")
        resolved[key] = value
    return resolved
