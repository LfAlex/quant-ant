"""来源标识：策略/因子的 AI 来源徽标与 `has_ai_factor`（票 113）。

徽标只由服务端计算，前端不拼文案。写入口只接受 `source`，
`origin`/`last_editor`/`ai_*` 属于服务端字段，AI 调用方不得直接写入。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from quant.strategy.config import StrategyConfig

BADGE_AI = "AI 生成"
BADGE_AI_EDITED = "AI 生成 · 人工已改"
BADGE_MANUAL_AI = "人工策略 · AI 调整"
BADGE_AI_FACTOR = "含 AI 因子"

AI_READONLY_FIELDS = frozenset({"origin", "last_editor", "ai_campaign_id", "ai_trial_id"})

ORIGINS = frozenset({"manual", "ai"})
LAST_EDITORS = frozenset({"manual", "ai", "system"})


def origin_badge(
    origin: str | None, last_editor: str | None, has_ai_factor: bool = False
) -> str | None:
    if origin == "ai":
        return BADGE_AI_EDITED if last_editor == "manual" else BADGE_AI
    if last_editor == "ai":
        return BADGE_MANUAL_AI
    if has_ai_factor:
        return BADGE_AI_FACTOR
    return None


def config_factor_names(config: StrategyConfig | Mapping[str, Any]) -> set[str]:
    data = config.to_dict() if isinstance(config, StrategyConfig) else dict(config)
    filters = data.get("filters") or {}
    names = {str(item.get("name")) for item in data.get("factors") or [] if item.get("name")}
    names |= set(filters.get("factor_min") or {})
    names |= set(filters.get("factor_max") or {})
    return names


def strategy_origin_payload(
    *,
    config: StrategyConfig | Mapping[str, Any],
    origin: str | None,
    last_editor: str | None,
    ai_campaign_id: int | None = None,
    ai_trial_id: int | None = None,
    ai_factor_names: frozenset[str] | set[str] = frozenset(),
) -> dict[str, Any]:
    has_ai_factor = bool(config_factor_names(config) & set(ai_factor_names))
    ai = (
        {"campaign_id": ai_campaign_id, "trial_id": ai_trial_id}
        if ai_campaign_id is not None or ai_trial_id is not None
        else None
    )
    return {
        "origin": origin or "manual",
        "last_editor": last_editor or "manual",
        "origin_badge": origin_badge(origin, last_editor, has_ai_factor),
        "has_ai_factor": has_ai_factor,
        "ai": ai,
    }


def factor_origin_payload(source_type: str | None) -> dict[str, Any]:
    """因子没有发布版本链：来源就是 `source_type`。"""
    source = source_type or "system"
    origin = "ai" if source == "ai" else ("manual" if source == "manual" else "system")
    last_editor = "ai" if source == "ai" else "manual"
    return {
        "origin": origin,
        "last_editor": last_editor,
        "origin_badge": origin_badge(origin, last_editor, False),
        "has_ai_factor": False,
    }


__all__ = [
    "AI_READONLY_FIELDS",
    "BADGE_AI",
    "BADGE_AI_EDITED",
    "BADGE_AI_FACTOR",
    "BADGE_MANUAL_AI",
    "LAST_EDITORS",
    "ORIGINS",
    "config_factor_names",
    "factor_origin_payload",
    "origin_badge",
    "strategy_origin_payload",
]
