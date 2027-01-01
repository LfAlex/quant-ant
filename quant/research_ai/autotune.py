"""One TPE proposal per request; evaluations stay in the regular research worker."""

import math
from typing import Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator

from quant.research_ai.publish import PublishError


class Parameter(BaseModel):
    kind: Literal["int", "float"]
    low: float = Field(allow_inf_nan=False)
    high: float = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_range(self):
        if self.low >= self.high or (
            self.kind == "int" and not (self.low.is_integer() and self.high.is_integer())
        ):
            raise ValueError("无效搜索区间")
        return self


class Search(BaseModel):
    objective: Literal["risk_adjusted_v1", "psr"] = "risk_adjusted_v1"
    campaign_id: int = Field(gt=0)
    snapshot_id: int = Field(gt=0)
    space: dict[str, Parameter] = Field(min_length=1, max_length=8)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    limit: int = Field(default=20, ge=1, le=200)


def suggest(search: Search, history: list[dict], baseline: dict | None = None) -> dict | None:
    try:
        import optuna
    except ImportError as exc:
        raise PublishError("AUTOTUNE_DISABLED", "请安装 autotune 可选依赖") from exc
    if len(history) >= search.limit:
        return None
    scores = [item["score"] if item["score"] is not None else -math.inf for item in history]
    if len(scores) > 20 and max(scores[-20:]) <= max(scores[:-20]):
        return None
    distributions: dict[str, optuna.distributions.BaseDistribution] = {
        name: optuna.distributions.IntDistribution(int(spec.low), int(spec.high))
        if spec.kind == "int"
        else optuna.distributions.FloatDistribution(spec.low, spec.high)
        for name, spec in sorted(search.space.items())
    }
    study = optuna.create_study(
        direction="maximize",
        sampler=optuna.samplers.TPESampler(seed=search.seed + len(history)),
        pruner=optuna.pruners.MedianPruner(),
    )
    for item in history:
        if item["score"] is None:
            continue
        study.add_trial(
            optuna.trial.create_trial(
                params=item["params"], distributions=distributions, value=item["score"]
            )
        )
    for _ in range(32):
        trial = study.ask(fixed_distributions=distributions)
        if trial.params != baseline and all(trial.params != item["params"] for item in history):
            return trial.params
        study.tell(trial, state=optuna.trial.TrialState.PRUNED)
    return None


def objective_score(metrics: dict) -> float | None:
    """Absolute form of the comparison score used in research_ai.evidence."""
    if metrics.get("degraded") or not metrics.get("n_trades"):
        return None
    values = []
    for key in ("total_return", "max_drawdown", "sharpe_ratio"):
        value = metrics.get(key)
        if not isinstance(value, (float, int)) or not math.isfinite(value):
            return None
        values.append(float(value))
    net, drawdown, sharpe = values
    return round(net - abs(drawdown) + 0.1 * sharpe, 8)


class SearchPruned(Exception):
    """Stop one proposal without cancelling its campaign or releasing its budget."""


class SearchMonitor:
    def __init__(self, past: list[dict]):
        import optuna

        study = optuna.create_study(
            direction="maximize",
            pruner=optuna.pruners.MedianPruner(
                n_startup_trials=5, n_warmup_steps=60, n_min_trials=5
            ),
        )
        for path in past:
            if path:
                steps = {int(key): float(value) for key, value in path.items()}
                study.add_trial(
                    optuna.trial.create_trial(value=steps[max(steps)], intermediate_values=steps)
                )
        self.trial = study.ask()
        self.path: dict[str, float] = {}
        self.first = self.peak = self.drawdown = 0.0

    def observe(self, step: int, nav: float) -> None:
        if not math.isfinite(nav) or nav <= 0:
            raise ValueError("自动调参净值无效")
        if step == 1:
            self.first = nav
        self.peak = max(self.peak, nav)
        self.drawdown = max(self.drawdown, 1 - nav / self.peak)
        if step % 20 == 0:
            value = nav / self.first - 1 - self.drawdown
            self.path[str(step)] = value
            self.trial.report(value, step)
            if self.trial.should_prune():
                raise SearchPruned(f"第 {step} 个交易日低于历史中位数，阶段分数 {value:.6f}")


def search_monitor(conn, trial: dict) -> SearchMonitor | None:
    if trial["action_type"] != "patch_config":
        return None
    table = conn.execute("SELECT to_regclass('research_search')").fetchone()
    if not table or not table[0]:
        return None
    row = conn.execute(
        """SELECT proposals FROM research_search WHERE campaign_id=%s
           AND proposals @> jsonb_build_array(jsonb_build_object('trial_id',%s::bigint))""",
        (trial["campaign_id"], trial["trial_id"]),
    ).fetchone()
    if not row:
        return None
    prior = []
    for proposal in row[0]:
        if proposal["trial_id"] == trial["trial_id"]:
            break
        prior.append(proposal["trial_id"])
    paths = conn.execute(
        """SELECT m.metrics->'search_path' FROM research_metric m
           JOIN research_trial t USING(trial_id) WHERE t.campaign_id=%s
           AND t.trial_id=ANY(%s) AND t.status='scored' AND m.window_name='research'
           AND m.verdict='ok' AND m.metrics ? 'search_path'""",
        (trial["campaign_id"], prior),
    )
    return SearchMonitor([r[0] for r in paths])


def exp3(
    weights: dict[str, float],
    chosen: str,
    reward: float,
    turnover: float,
    *,
    rate: float = 0.05,
    penalty: float = 0.1,
    cap: float = 0.1,
) -> dict[str, float]:
    names = sorted(weights)
    prior = np.array([weights[name] for name in names], dtype=float)
    if (
        chosen not in names
        or not np.isfinite(prior).all()
        or (prior <= 0).any()
        or not math.isclose(prior.sum(), 1, abs_tol=1e-8)
        or not all(map(math.isfinite, (reward, turnover, rate, penalty, cap)))
        or not 0 < rate <= 1
        or not 0 < cap <= 1
        or min(turnover, penalty) < 0
    ):
        raise ValueError("非法 EXP3 输入")
    probabilities = (1 - rate) * prior + rate / len(names)
    index = names.index(chosen)
    updated = prior.copy()
    gain = np.clip(reward - penalty * turnover, -1, 1)
    updated[index] *= np.exp(rate * gain / (len(names) * probabilities[index]))
    updated /= updated.sum()
    if np.max(np.abs(updated - prior)) > cap:
        raise PublishError("WEIGHT_CHANGE_LIMIT", "单步调权超限")
    return dict(zip(names, updated.tolist(), strict=True))
