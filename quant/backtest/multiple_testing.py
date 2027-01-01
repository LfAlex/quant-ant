"""PSR / DSR / CSCV-PBO / 置换检验的唯一实现。

统一口径见设计文档 §5.2–5.3：
- 输入为同一频率、未年化的日收益；
- 样本不足、零波动、分母非正时返回 ``indeterminate``，不填 0/1；
- 试验分布优先使用实际候选 Sharpe，未知时退化为单位方差假设。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, cast

import numpy as np
import pandas as pd
from scipy import stats

MIN_SAMPLES = 30
DEFAULT_BLOCKS = 4
DEFAULT_MAX_SPLITS = 5000
_EULER_MASCHERONI = 0.5772156649015329


@dataclass(frozen=True)
class StatResult:
    value: float | None
    status: str
    reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def determinate(self) -> bool:
        return self.value is not None


def _indeterminate(reason: str, **details: Any) -> StatResult:
    return StatResult(None, "indeterminate", reason, details)


def _clean(values: Any) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    if array.ndim != 1:
        raise ValueError("收益序列必须是一维")
    return array[np.isfinite(array)]


def _moments(values: np.ndarray) -> tuple[float, float, float]:
    sharpe = float(np.mean(values) / np.std(values, ddof=1))
    skewness = float(stats.skew(values, bias=False))
    kurtosis = float(stats.kurtosis(values, fisher=False, bias=False))
    return sharpe, skewness, kurtosis


def _is_degenerate(std: float, mean: float) -> bool:
    return std <= 1e-12 * max(1.0, abs(mean)) or not math.isfinite(std)


def sample_sharpe(
    returns: Any,
    *,
    risk_free_rate: float = 0.0,
    annualization: int = 252,
) -> float | None:
    """未年化的样本夏普；零波动返回 None。"""
    values = _clean(returns)
    if len(values) < 2:
        return None
    excess = values - risk_free_rate / annualization
    std = float(np.std(excess, ddof=1))
    if _is_degenerate(std, float(np.mean(excess))):
        return None
    return float(np.mean(excess) / std)


def annualized_sharpe(
    returns: Any,
    *,
    risk_free_rate: float = 0.0,
    annualization: int = 252,
) -> float | None:
    daily = sample_sharpe(returns, risk_free_rate=risk_free_rate, annualization=annualization)
    return None if daily is None else daily * math.sqrt(annualization)


def expected_max_sharpe(n_trials: int, sharpe_std: float = 1.0) -> float:
    """N 次独立试验下最大 Sharpe 的期望（Bailey & López de Prado）。"""
    if n_trials < 2 or sharpe_std <= 0:
        return 0.0
    upper = stats.norm.ppf(1.0 - 1.0 / n_trials)
    adjusted = stats.norm.ppf(1.0 - 1.0 / (n_trials * math.e))
    return float(sharpe_std * ((1.0 - _EULER_MASCHERONI) * upper + _EULER_MASCHERONI * adjusted))


def _psr_from_moments(
    sharpe: float,
    n: int,
    skewness: float,
    kurtosis: float,
    sr_star: float,
) -> StatResult:
    # kurtosis 为 Pearson 峰度（正态 = 3）
    if n < MIN_SAMPLES:
        return _indeterminate("样本不足（n<30）", n=n)
    denominator = 1.0 - skewness * sharpe + (kurtosis - 1.0) / 4.0 * sharpe**2
    if denominator <= 0 or not math.isfinite(denominator):
        return _indeterminate(
            "PSR 分母非正",
            n=n,
            sharpe=sharpe,
            skewness=skewness,
            kurtosis=kurtosis,
            denominator=denominator,
        )
    z_score = (sharpe - sr_star) * math.sqrt(n - 1) / math.sqrt(denominator)
    return StatResult(
        float(stats.norm.cdf(z_score)),
        "ok",
        details={
            "n": n,
            "sharpe": sharpe,
            "skewness": skewness,
            "kurtosis": kurtosis,
            "sr_star": sr_star,
            "denominator": denominator,
        },
    )


def psr(
    returns: Any,
    sr_star: float = 0.0,
    *,
    risk_free_rate: float = 0.0,
    annualization: int = 252,
    min_samples: int = MIN_SAMPLES,
) -> StatResult:
    """Probabilistic Sharpe Ratio，输入为未年化日收益。"""
    values = _clean(returns)
    if len(values) < min_samples:
        return _indeterminate(f"样本不足（n<{min_samples}）", n=len(values))
    excess = values - risk_free_rate / annualization
    std = float(np.std(excess, ddof=1))
    if _is_degenerate(std, float(np.mean(excess))):
        return _indeterminate("零波动", n=len(values))
    sharpe, skewness, kurtosis = _moments(excess)
    result = _psr_from_moments(sharpe, len(values), skewness, kurtosis, float(sr_star))
    if result.status != "ok":
        return result
    return StatResult(result.value, "ok", details=result.details)


def psr_from_moments(
    sharpe: float,
    n: int,
    skewness: float,
    kurtosis: float,
    sr_star: float = 0.0,
) -> StatResult:
    """已知样本矩时的 PSR，供数值 fixture 与摘要统计复用。"""
    return _psr_from_moments(
        float(sharpe), int(n), float(skewness), float(kurtosis), float(sr_star)
    )


def _effective_trials(trial_returns: Any) -> tuple[float, float]:
    frame = pd.DataFrame(trial_returns).dropna(how="all").fillna(0.0)
    count = frame.shape[1]
    if count < 2:
        return float(count), 0.0
    matrix = frame.to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        correlations = np.corrcoef(matrix, rowvar=False)
    if not np.isfinite(correlations).any():
        return float(count), 0.0
    mask = ~np.eye(count, dtype=bool)
    mean_correlation = float(np.nanmean(correlations[mask]))
    if not math.isfinite(mean_correlation):
        mean_correlation = 0.0
    mean_correlation = min(max(mean_correlation, 0.0), 0.999)
    effective = count / (1.0 + (count - 1) * mean_correlation)
    return float(max(1, min(count, int(round(effective))))), mean_correlation


def dsr(
    returns: Any,
    trial_sharpes: Any | None = None,
    *,
    n_trials: int | None = None,
    trial_returns: Any | None = None,
    risk_free_rate: float = 0.0,
    annualization: int = 252,
    assumed_trial_sharpe_std: float | None = None,
) -> StatResult:
    """Deflated Sharpe Ratio。

    ``trial_sharpes`` 为同频未年化 Sharpe；未提供时按 ``n_trials`` 与
    ``assumed_trial_sharpe_std`` 估计试验分布。主结果使用保守的 ``N_trial``；
    提供 ``trial_returns`` 时额外在 details 里给出 ``N_eff`` 口径。
    """
    values = _clean(returns)
    if len(values) < MIN_SAMPLES:
        return _indeterminate(f"样本不足（n<{MIN_SAMPLES}）", n=len(values))
    std = float(np.std(values - risk_free_rate / annualization, ddof=1))
    if _is_degenerate(std, float(np.mean(values))):
        return _indeterminate("零波动", n=len(values))

    sharpes = _clean(trial_sharpes) if trial_sharpes is not None else np.array([])
    if n_trials is None:
        n_trials = len(sharpes) if len(sharpes) else None
    if n_trials is None or n_trials < 2:
        return _indeterminate("试验次数不足", n_trials=n_trials)

    if len(sharpes) >= 2:
        sharpe_std = float(np.std(sharpes, ddof=1))
    elif assumed_trial_sharpe_std is not None:
        sharpe_std = float(assumed_trial_sharpe_std)
    else:
        sharpe_std = 1.0 / math.sqrt(annualization)
    if sharpe_std <= 0 or not math.isfinite(sharpe_std):
        return _indeterminate("试验 Sharpe 分布无波动", n_trials=n_trials)

    excess = values - risk_free_rate / annualization
    sharpe, skewness, kurtosis = _moments(excess)
    sr_star = expected_max_sharpe(int(n_trials), sharpe_std)
    primary = _psr_from_moments(sharpe, len(values), skewness, kurtosis, sr_star)
    details: dict[str, Any] = {
        "n": len(values),
        "sharpe": sharpe,
        "skewness": skewness,
        "kurtosis": kurtosis,
        "n_trials": int(n_trials),
        "trial_sharpe_std": sharpe_std,
        "sr_star": sr_star,
    }
    if trial_returns is not None:
        n_eff, mean_correlation = _effective_trials(trial_returns)
        sr_star_eff = expected_max_sharpe(int(n_eff), sharpe_std)
        secondary = _psr_from_moments(sharpe, len(values), skewness, kurtosis, sr_star_eff)
        details.update(
            {
                "n_eff": n_eff,
                "mean_trial_correlation": mean_correlation,
                "sr_star_n_eff": sr_star_eff,
                "dsr_n_eff": secondary.value,
            }
        )
    if primary.status != "ok":
        return _indeterminate(primary.reason or "PSR 不可判定", **details)
    return StatResult(primary.value, "ok", details=details)


def legacy_deflated_sharpe(
    sharpe_annualized: float,
    n_trials: int,
    skewness: float = 0.0,
    kurtosis: float = 3.0,
    *,
    annualization: int = 252,
) -> float:
    """兼容旧 ``PerformanceCalculator.calculate_dsr`` 签名。

    没有收益序列时以一年（``annualization`` 个样本）作为有效样本数，
    并假设单次试验 Sharpe 方差为 1（年化口径），与旧口径保持单调。
    """
    if n_trials <= 1:
        return 0.0
    scale = math.sqrt(annualization)
    sr_star = expected_max_sharpe(n_trials, 1.0) / scale
    result = _psr_from_moments(
        float(sharpe_annualized) / scale,
        annualization,
        skewness,
        kurtosis,
        sr_star,
    )
    return 0.0 if result.value is None else float(result.value)


def _column_sharpes(returns: pd.DataFrame) -> np.ndarray:
    mean = cast(pd.Series, returns.mean(axis=0)).to_numpy(dtype=float)
    std = cast(pd.Series, returns.std(axis=0, ddof=1)).to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        values = np.where(std > 0, mean / std * math.sqrt(252.0), 0.0)
    return np.nan_to_num(values, nan=0.0, posinf=0.0, neginf=0.0)


def pbo(
    returns_matrix: Any,
    *,
    n_blocks: int = DEFAULT_BLOCKS,
    min_candidates: int = 2,
    max_splits: int = DEFAULT_MAX_SPLITS,
    seed: int | None = None,
    embargo: int = 0,
) -> StatResult:
    """CSCV 组合对称交叉验证的 PBO。

    输入为同一时间网格上的候选日收益矩阵（行=日期，列=候选）。
    """
    frame = pd.DataFrame(returns_matrix)
    frame = frame.apply(pd.to_numeric, errors="coerce")
    frame = frame.replace([np.inf, -np.inf], np.nan)
    frame = frame.dropna(how="all").fillna(0.0)
    n_rows, n_candidates = frame.shape
    if n_candidates < max(2, min_candidates):
        return _indeterminate("候选数不足", candidates=n_candidates)
    blocks = min(int(n_blocks), n_rows // 2)
    blocks -= blocks % 2
    if blocks < 2:
        return _indeterminate("时间块不足", rows=n_rows, blocks=blocks)
    usable = frame.iloc[: (n_rows // blocks) * blocks]
    chunks = np.array_split(np.arange(len(usable)), blocks)
    splits = list(combinations(range(blocks), blocks // 2))
    sampled = False
    if len(splits) > max_splits:
        rng = np.random.default_rng(seed)
        picks = rng.choice(len(splits), size=max_splits, replace=False)
        splits = [splits[index] for index in sorted(picks)]
        sampled = True
    overfit = 0
    evaluated = 0
    for chosen in splits:
        is_index = np.concatenate([chunks[index] for index in chosen])
        oos_index = np.concatenate(
            [chunks[index] for index in range(blocks) if index not in chosen]
        )
        if embargo > 0:
            is_index = is_index[:-embargo] if len(is_index) > embargo else is_index
            oos_index = oos_index[embargo:] if len(oos_index) > embargo else oos_index
        if len(is_index) < 2 or len(oos_index) < 2:
            continue
        is_scores = _column_sharpes(usable.iloc[is_index])
        oos_scores = _column_sharpes(usable.iloc[oos_index])
        best = int(np.argmax(is_scores))
        neighbors = len(oos_scores) - 1
        if neighbors <= 0:
            continue
        percentile = (
            float((oos_scores < oos_scores[best]).sum())
            + 0.5 * float((oos_scores == oos_scores[best]).sum())
        ) / neighbors
        evaluated += 1
        if percentile <= 0.5:
            overfit += 1
    if evaluated == 0:
        return _indeterminate("无有效切分", rows=n_rows, blocks=blocks)
    return StatResult(
        overfit / evaluated,
        "ok",
        details={
            "combinations": evaluated,
            "blocks": blocks,
            "candidates": n_candidates,
            "observations": len(usable),
            "sampled_splits": sampled,
        },
    )


def permutation_test(
    strategy_returns: Any,
    weights: Any | None = None,
    forward_returns: Any | None = None,
    *,
    n_permutations: int = 100,
    seed: int = 0,
    mode: str = "labels",
    block_size: int = 1,
    risk_free_rate: float = 0.0,
    annualization: int = 252,
) -> StatResult:
    """保持策略、成本与股票池不变，置换前瞻标签或收益结构。

    ``labels`` 模式逐日打乱候选股票的前瞻收益标签，用原持仓权重重新计算
    组合收益，并扣除原策略的逐日成本拖累；``blocks`` 模式对策略日收益做
    循环块置换，检验时间结构是否显著。
    """
    actual = pd.Series(strategy_returns, dtype=float).dropna()
    if len(actual) < MIN_SAMPLES:
        return _indeterminate(f"样本不足（n<{MIN_SAMPLES}）", n=len(actual))
    observed = sample_sharpe(actual, risk_free_rate=risk_free_rate, annualization=annualization)
    if observed is None:
        return _indeterminate("零波动", n=len(actual))
    observed_annualized = observed * math.sqrt(annualization)
    count = int(n_permutations)
    if count <= 0:
        return _indeterminate("置换次数不足", n_permutations=count)
    rng = np.random.default_rng(seed)

    if mode == "labels":
        if weights is None or forward_returns is None:
            raise ValueError("labels 模式需要 weights 与 forward_returns")
        weight_frame = pd.DataFrame(weights, dtype=float).reindex(
            index=actual.index, columns=pd.DataFrame(forward_returns).columns
        )
        forward = pd.DataFrame(forward_returns, dtype=float).reindex(
            index=actual.index, columns=weight_frame.columns
        )
        weight_values = weight_frame.fillna(0.0).to_numpy(dtype=float)
        forward_values = forward.to_numpy(dtype=float)
        eligible = np.isfinite(forward_values)
        gross = np.nansum(weight_values * forward_values, axis=1)
        cost_drag = pd.Series(gross - actual.to_numpy(), index=actual.index).fillna(0.0)
        null_returns = np.zeros((len(actual), count), dtype=float)
        for index in range(count):
            permuted = forward_values.copy()
            for row in range(len(permuted)):
                columns = np.flatnonzero(eligible[row])
                if len(columns) < 2:
                    continue
                permuted[row, columns] = permuted[row, rng.permutation(columns)]
            gross_permuted = np.nansum(weight_values * permuted, axis=1)
            null_returns[:, index] = gross_permuted - cost_drag.to_numpy()
        null_sharpes = [
            sample_sharpe(
                null_returns[:, index],
                risk_free_rate=risk_free_rate,
                annualization=annualization,
            )
            for index in range(count)
        ]
        details: dict[str, Any] = {
            "mode": mode,
            "null_returns": null_returns,
            "n_permutations": count,
            "observed_sharpe": observed_annualized,
        }
    elif mode == "blocks":
        size = max(1, int(block_size))
        values = actual.to_numpy(dtype=float)
        n_rows = len(values)
        null_sharpes = []
        for _ in range(count):
            pieces = []
            while sum(len(piece) for piece in pieces) < n_rows:
                start = int(rng.integers(0, n_rows))
                pieces.append(np.take(values, range(start, start + size), mode="wrap"))
            null_sharpes.append(
                sample_sharpe(
                    np.concatenate(pieces)[:n_rows],
                    risk_free_rate=risk_free_rate,
                    annualization=annualization,
                )
            )
        details = {
            "mode": mode,
            "n_permutations": count,
            "block_size": size,
            "observed_sharpe": observed_annualized,
        }
    else:
        raise ValueError(f"未知置换模式：{mode}")

    finite = [value for value in null_sharpes if value is not None]
    if not finite:
        return _indeterminate("置换样本零波动", **details)
    annualized = np.array(finite, dtype=float) * math.sqrt(annualization)
    p_value = (1.0 + float((annualized >= observed_annualized).sum())) / (len(finite) + 1.0)
    details.update(
        {
            "null_sharpes": annualized.tolist(),
            "null_mean_sharpe": float(np.mean(annualized)),
            "null_p95_sharpe": float(np.percentile(annualized, 95)),
        }
    )
    return StatResult(p_value, "ok", details=details)


def cpcv(
    returns: Any,
    *,
    n_blocks: int = 6,
    max_paths: int = 20,
    purge: int = 0,
    embargo: int = 0,
    seed: int | None = None,
    annualization: int = 252,
) -> StatResult:
    """Combinatorial Purged CV：多个时间块组合产生多条 OOS 路径。"""
    values = _clean(returns)
    if len(values) < MIN_SAMPLES:
        return _indeterminate(f"样本不足（n<{MIN_SAMPLES}）", n=len(values))
    blocks = min(int(n_blocks), len(values) // 2)
    if blocks < 2:
        return _indeterminate("时间块不足", blocks=blocks)
    usable = values[: (len(values) // blocks) * blocks]
    chunks = np.array_split(usable, blocks)
    splits = list(combinations(range(blocks), blocks // 2))
    sampled = False
    if len(splits) > max_paths:
        rng = np.random.default_rng(seed)
        picks = rng.choice(len(splits), size=max_paths, replace=False)
        splits = [splits[index] for index in sorted(picks)]
        sampled = True
    trim = max(0, purge) + max(0, embargo)
    path_sharpes: list[float] = []
    path_returns: list[np.ndarray] = []
    for chosen in splits:
        pieces = []
        for block in chosen:
            chunk = chunks[block]
            start = trim
            end = len(chunk) - trim
            if end - start >= 2:
                pieces.append(chunk[start:end])
        if not pieces:
            continue
        path = np.concatenate(pieces)
        daily = sample_sharpe(path, annualization=annualization)
        if daily is not None:
            path_sharpes.append(daily * math.sqrt(annualization))
            path_returns.append(path)
    if not path_sharpes:
        return _indeterminate("无有效 CPCV 路径", blocks=blocks)
    distribution = np.array(path_sharpes, dtype=float)
    daily_sharpes = distribution / math.sqrt(annualization)
    return StatResult(
        float(np.median(distribution)),
        "ok",
        details={
            "path_sharpes": distribution.tolist(),
            "path_sharpes_daily": daily_sharpes.tolist(),
            "path_returns": [path.tolist() for path in path_returns],
            "n_paths": int(len(distribution)),
            "blocks": blocks,
            "sampled_paths": sampled,
            "max_paths": max_paths,
            "purge": purge,
            "embargo": embargo,
            "median": float(np.median(distribution)),
            "mean": float(np.mean(distribution)),
            "std": float(np.std(distribution, ddof=1)) if len(distribution) > 1 else 0.0,
            "p05": float(np.percentile(distribution, 5)),
            "p95": float(np.percentile(distribution, 95)),
            "positive_ratio": float((distribution > 0).mean()),
        },
    )


def minbtl(
    n_trials: int,
    target_sharpe: float,
    *,
    observed_periods: int | None = None,
    annualization: int = 252,
) -> StatResult:
    """Minimum Backtest Length：给定试验数，达到目标 Sharpe 所需样本长度。"""
    if n_trials < 2:
        return _indeterminate("试验次数不足", n_trials=n_trials)
    if target_sharpe <= 0 or not math.isfinite(target_sharpe):
        return _indeterminate("目标 Sharpe 非法", target_sharpe=target_sharpe)
    daily_target = target_sharpe / math.sqrt(annualization)
    required = 2.0 * math.log(n_trials) / daily_target**2
    details: dict[str, Any] = {
        "n_trials": int(n_trials),
        "target_sharpe": float(target_sharpe),
        "required_periods": required,
        "required_years": required / annualization,
    }
    if observed_periods is not None:
        observed = int(observed_periods)
        max_supported = (
            math.sqrt(2.0 * math.log(n_trials) / observed) * math.sqrt(annualization)
            if observed > 0
            else None
        )
        details.update(
            {
                "observed_periods": observed,
                "sufficient": observed >= required,
                "max_supported_sharpe": max_supported,
            }
        )
    return StatResult(required, "ok", details=details)


def spa_test(
    candidate_returns: Any,
    benchmark_returns: Any | None = None,
    *,
    n_bootstrap: int = 1000,
    block_size: int = 5,
    seed: int = 0,
) -> StatResult:
    """White's Reality Check / SPA：最优候选是否整体显著优于基准。"""
    frame = pd.DataFrame(candidate_returns).apply(pd.to_numeric, errors="coerce")
    frame = frame.replace([np.inf, -np.inf], np.nan).dropna(how="all").fillna(0.0)
    if frame.empty or frame.shape[1] < 1 or len(frame) < MIN_SAMPLES:
        return _indeterminate("候选或样本不足", n=len(frame))
    if benchmark_returns is None:
        benchmark = pd.Series(0.0, index=frame.index)
    else:
        benchmark = pd.Series(benchmark_returns, dtype=float).reindex(frame.index)
        benchmark = benchmark.fillna(0.0)
    excess = frame.sub(benchmark, axis=0)
    count = len(excess)
    averages = cast(pd.Series, excess.mean(axis=0))
    means = averages.to_numpy(dtype=float)
    statistic = float(np.max(math.sqrt(count) * means))
    bootstraps = int(n_bootstrap)
    if bootstraps <= 0:
        return _indeterminate("bootstrap 次数不足", n_bootstrap=bootstraps)
    size = min(max(1, int(block_size)), count)
    blocks_needed = math.ceil(count / size)
    rng = np.random.default_rng(seed)
    values = np.empty(bootstraps, dtype=float)
    for index in range(bootstraps):
        starts = rng.integers(0, count, size=blocks_needed)
        positions = np.concatenate([np.arange(start, start + size) % count for start in starts])[
            :count
        ]
        sampled_means = excess.iloc[positions].mean(axis=0).to_numpy(dtype=float)
        centered = math.sqrt(count) * (sampled_means - means)
        values[index] = float(np.max(centered))
    p_value = (1.0 + float((values >= statistic).sum())) / (bootstraps + 1.0)
    best = str(averages.idxmax())
    return StatResult(
        p_value,
        "ok",
        details={
            "best_candidate": best,
            "best_excess_return": float(np.max(means)),
            "statistic": statistic,
            "n_bootstrap": bootstraps,
            "block_size": size,
            "candidates": frame.shape[1],
            "observations": count,
        },
    )


DEGENERATE = "DEGENERATE"


@dataclass(frozen=True)
class DegenerateThresholds:
    min_holdings: int = 3
    max_empty_ratio: float = 0.5
    max_single_stock_contribution: float = 0.4
    max_single_day_contribution: float = 0.3
    min_turnover: float = 1e-4
    max_turnover: float = 10.0


@dataclass(frozen=True)
class DegenerateIssue:
    rule: str
    value: float
    threshold: float
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": DEGENERATE,
            "rule": self.rule,
            "value": self.value,
            "threshold": self.threshold,
            "message": self.message,
        }


@dataclass(frozen=True)
class DegenerateReport:
    issues: tuple[DegenerateIssue, ...]
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def degenerate(self) -> bool:
        return bool(self.issues)

    @property
    def status(self) -> str:
        return DEGENERATE if self.issues else "OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "degenerate": self.degenerate,
            "issues": [issue.to_dict() for issue in self.issues],
            "details": self.details,
        }


def _concentration(values: Any) -> float | None:
    array = np.abs(np.asarray(values, dtype=float))
    array = array[np.isfinite(array)]
    total = float(array.sum())
    if total <= 0 or len(array) == 0:
        return None
    return float(array.max() / total)


def detect_degenerate(
    holdings: Any,
    daily_returns: Any | None = None,
    *,
    stock_contributions: Any | None = None,
    turnover: float | None = None,
    thresholds: DegenerateThresholds | None = None,
) -> DegenerateReport:
    """假 alpha / 退化组合检测，返回 ``DEGENERATE`` 明细。"""
    limits = thresholds or DegenerateThresholds()
    counts = pd.Series(holdings, dtype=float).dropna().to_numpy()
    issues: list[DegenerateIssue] = []
    details: dict[str, Any] = {}

    if len(counts):
        empty_ratio = float((counts <= 0).mean())
        details["empty_ratio"] = empty_ratio
        if empty_ratio > limits.max_empty_ratio:
            issues.append(
                DegenerateIssue(
                    "empty_ratio",
                    empty_ratio,
                    limits.max_empty_ratio,
                    f"空仓率 {empty_ratio:.0%} 超过上限 {limits.max_empty_ratio:.0%}",
                )
            )
        positive = counts[counts > 0]
        median_holdings = float(np.median(positive)) if len(positive) else 0.0
        details["median_holdings"] = median_holdings
        if median_holdings < limits.min_holdings:
            issues.append(
                DegenerateIssue(
                    "holdings_collapse",
                    median_holdings,
                    float(limits.min_holdings),
                    f"持仓中位数 {median_holdings:g} 低于下限 {limits.min_holdings}",
                )
            )

    if daily_returns is not None:
        concentration = _concentration(daily_returns)
        if concentration is not None:
            details["single_day_contribution"] = concentration
            if concentration > limits.max_single_day_contribution:
                issues.append(
                    DegenerateIssue(
                        "single_day_contribution",
                        concentration,
                        limits.max_single_day_contribution,
                        f"单日贡献 {concentration:.0%} 超过上限 "
                        f"{limits.max_single_day_contribution:.0%}",
                    )
                )

    if stock_contributions is not None:
        contribution = _concentration(stock_contributions)
        if contribution is not None:
            details["single_stock_contribution"] = contribution
            if contribution > limits.max_single_stock_contribution:
                issues.append(
                    DegenerateIssue(
                        "single_stock_contribution",
                        contribution,
                        limits.max_single_stock_contribution,
                        f"单票贡献 {contribution:.0%} 超过上限 "
                        f"{limits.max_single_stock_contribution:.0%}",
                    )
                )

    if turnover is not None:
        details["turnover"] = float(turnover)
        if turnover < limits.min_turnover:
            issues.append(
                DegenerateIssue(
                    "turnover_too_low",
                    float(turnover),
                    limits.min_turnover,
                    f"换手 {turnover:g} 低于下限 {limits.min_turnover:g}",
                )
            )
        elif turnover > limits.max_turnover:
            issues.append(
                DegenerateIssue(
                    "turnover_too_high",
                    float(turnover),
                    limits.max_turnover,
                    f"换手 {turnover:g} 高于上限 {limits.max_turnover:g}",
                )
            )

    return DegenerateReport(tuple(issues), details)
