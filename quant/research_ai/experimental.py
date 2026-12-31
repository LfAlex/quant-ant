"""候选因子只在研究进程内计算，不写生产因子分区。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant.factor.dsl import compile_expression
from quant.research_ai.actions import ActionName
from quant.research_ai.compiler import CompiledAction, config_diff
from quant.strategy.config import StrategyConfig, known_factor_names

FIELDS = {"open", "high", "low", "close", "volume", "amount"}
FACTOR_ACTIONS = {ActionName.PROPOSE_FACTOR, ActionName.MUTATE_FACTOR, ActionName.DROP_FACTOR}


def candidate_factor(conn, campaign_id, action, payload, base):
    data = base.to_dict()
    factors = data["factors"]
    allowed = set(known_factor_names())
    if action == ActionName.DROP_FACTOR:
        target = payload["factor_name"]
        if target not in base.factor_names or len(factors) == 1:
            raise ValueError("无法移除指定因子")
        remaining = [item for item in factors if item["name"] != target]
        total = sum(item["weight"] for item in remaining)
        for item in remaining:
            item["weight"] /= total
        data["factors"] = remaining
    else:
        if action == ActionName.MUTATE_FACTOR:
            parent = conn.execute(
                """SELECT 1 FROM research_trial WHERE campaign_id=%s
              AND trial_id=%s AND action_type IN ('propose_factor','mutate_factor')""",
                (campaign_id, payload["parent_trial_id"]),
            ).fetchone()
            if not parent:
                raise ValueError("缺少同项目父因子")
        expression = compile_expression(payload["dsl"], fields=FIELDS)
        name = "ai_" + expression.spec_hash[:20]
        allowed.add(name)
        for item in factors:
            item["weight"] *= 0.9
        factors.append({"name": name, "weight": 0.1, "pre": []})
    config = StrategyConfig.from_dict(data, known_factors=allowed)
    return CompiledAction(
        action=action.value,
        status="compiled",
        trial_required=True,
        config=config,
        config_hash=config.config_hash,
        resolved_config_hash=config.config_hash,
        diff=config_diff(base.to_dict(), config.to_dict()),
        payload=payload,
    )


def trial_config(trial):
    allowed = set(known_factor_names())
    if trial.get("dsl"):
        expression = compile_expression(trial["dsl"], fields=FIELDS)
        allowed.add("ai_" + expression.spec_hash[:20])
    return StrategyConfig.from_dict(dict(trial["resolved_config"]), known_factors=allowed)


def evaluate_factor(dsl, bars, panels, protocol):
    expression = compile_expression(dsl, fields=FIELDS)
    dates = pd.to_datetime(bars["trade_date" if "trade_date" in bars else "date"])

    def pivot(field):
        values = pd.DataFrame({"day": dates, "symbol": bars["symbol"], "value": bars[field]})
        return (
            values.drop_duplicates(["day", "symbol"], keep="last")
            .pivot(index="day", columns="symbol", values="value")
            .sort_index()
        )

    frames = {
        name: pivot(name)
        for name in FIELDS
        if name in bars and ('"' + name + '"') in expression.canonical
    }
    close = pivot("close") if "close" not in frames else frames["close"]
    raw = expression.evaluate(frames).replace([np.inf, -np.inf], np.nan).where(close.notna())
    coverage = float(raw.count().sum() / max(1, close.count().sum()))
    if coverage < protocol["min_coverage"] or raw.nunique(axis=1).max() < 2:
        raise ValueError("因子覆盖不足或截面无区分度")
    ranked = raw.rank(axis=1, pct=True)
    forward = close.shift(-1) / close - 1
    ic = ranked.corrwith(forward.rank(axis=1), axis=1).dropna()
    correlations = {}
    for key, panel in panels.items():
        panel = panel.copy(deep=False)
        panel.index = pd.to_datetime(panel.index)
        aligned = panel.reindex(index=ranked.index, columns=ranked.columns)
        series = ranked.corrwith(aligned.rank(axis=1), axis=1).dropna()
        if len(series):
            correlations[key] = round(float(series.mean()), 6)
    if any(abs(v) > protocol["max_correlation"] for v in correlations.values()):
        raise ValueError("候选因子与基线因子相关性超限")
    name = "ai_" + expression.spec_hash[:20]
    panels[name] = ranked
    return {
        "name": name,
        "coverage": coverage,
        "rank_ic": float(ic.mean()) if len(ic) else None,
        "ic_days": len(ic),
        "correlations": correlations,
    }
