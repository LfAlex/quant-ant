"""Curated drafts; missing factors block creation rather than silently changing weights."""

from quant.strategy.config import StrategyConfig, known_factor_names

CATALOG = {
    "均线金叉": ("趋势", "ma_cross", 1.0, 30),
    "缠论买点": ("结构", "chan_buy_point", 1.0, 20),
    "热点题材": ("情绪", "emotion_score", 1.0, 5),
    "事件驱动": ("事件", "event_surprise", 1.0, 5),
    "成长质量": ("质量", "roe_ttm", 1.0, 60),
    "预期重估": ("估值", "pe_ttm", 1.0, 60),
}


def templates(known: set[str] | None = None) -> list[dict]:
    registry = known_factor_names() if known is None else known
    results = []
    for name, (style, factor, direction, days) in CATALOG.items():
        missing = [] if factor in registry else [factor]
        draft = None
        if not missing:
            draft = StrategyConfig.from_dict(
                {
                    "name": name + "草稿",
                    "factors": [{"name": factor, "weight": direction}],
                    "selection": {"top_n": 10},
                    "exit_rules": {"stop_loss": 0.08, "max_holding_days": days},
                },
                known_factors=set(registry),
            ).to_dict()
        results.append({"name": name, "style": style, "missing": missing, "config": draft})
    return results
