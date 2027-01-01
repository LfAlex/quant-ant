"""Cross-sectional style and industry estimates from dated, lagged exposures."""

from dataclasses import asdict, dataclass
from hashlib import sha256
from statistics import NormalDist

import numpy as np
import pandas as pd

STYLES = (
    "size",
    "beta",
    "momentum",
    "residual_volatility",
    "nonlinear_size",
    "book_to_price",
    "liquidity",
    "earnings_yield",
    "growth",
    "leverage",
)


@dataclass(frozen=True)
class Corrections:
    newey_west: bool = True
    eigen_adjust: bool = True
    bayes_shrink: bool = True
    vol_regime: bool = True


def exposures(raw: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    if raw.index.has_duplicates or raw.empty or pd.isna(raw["industry"].to_numpy()).any():
        raise ValueError("必须提供唯一标的与当期行业")
    cap = raw["float_cap"].to_numpy(dtype=float)
    if not np.isfinite(cap).all() or (cap <= 0).any():
        raise ValueError("自由流通市值必须为正")
    frame = raw.copy()
    frame["size"] = np.log(frame["float_cap"])
    size = (frame["size"] - frame["size"].mean()) / max(float(frame["size"].std(ddof=0)), 1e-12)
    frame["nonlinear_size"] = size**3
    styles = pd.DataFrame(frame[list(STYLES)].astype(float).replace([np.inf, -np.inf], np.nan))
    missing = pd.DataFrame(styles.isna())
    styles = styles.fillna(
        styles.groupby(frame["industry"], observed=True).transform("median")
    ).fillna(styles.median())
    if not np.isfinite(styles.to_numpy(dtype=float)).all():
        raise ValueError("截面存在整列缺失的风格因子")
    normal = NormalDist()
    for name in STYLES:
        values = pd.Series(styles[name])
        median = values.median()
        width = 5 * (values - median).abs().median()
        if width > 0:
            values = values.clip(median - width, median + width)
        ranks = (values.rank() - 0.5) / len(values)
        styles[name] = ranks.map(normal.inv_cdf)
    industry = pd.get_dummies(frame["industry"], prefix="industry", drop_first=True, dtype=float)
    return pd.concat([styles, industry], axis=1).assign(country=1.0), missing


def cross_section(design: pd.DataFrame, returns: pd.Series, cap: pd.Series):
    target = returns.reindex(design.index)
    valid = target.notna()
    if valid.sum() <= design.shape[1]:
        raise ValueError("有效股票数不足")
    weights = cap.reindex(design.index).to_numpy(dtype=float)[valid.to_numpy()] ** 0.25
    matrix = design.loc[valid].to_numpy(dtype=float)
    values = target.to_numpy(dtype=float)[valid.to_numpy()]
    factors = np.linalg.lstsq(matrix * weights[:, None], values * weights, rcond=None)[0]
    residual = pd.Series(values - matrix @ factors, index=design.index[valid.to_numpy()])
    return pd.Series(factors, index=design.columns), residual


@dataclass
class RiskEstimate:
    design: pd.DataFrame
    covariance: pd.DataFrame
    specific: pd.Series
    imputed: pd.DataFrame
    degraded: bool
    corrections: Corrections

    def digest(self) -> str:
        content = sha256(str((asdict(self.corrections), self.degraded)).encode())
        for frame in (self.design, self.covariance, self.specific, self.imputed):
            encoded = frame.to_json(orient="split", double_precision=15)
            assert encoded is not None
            content.update(encoded.encode())
        return content.hexdigest()

    def asset_covariance(self, names: list[str]) -> np.ndarray:
        if self.degraded:
            raise ValueError("RISK_MODEL_DEGRADED")
        matrix = self.design.loc[names].to_numpy()
        return matrix @ self.covariance.to_numpy() @ matrix.T + np.diag(self.specific.loc[names])


DEFAULT_CORRECTIONS = Corrections()


def estimate(
    raw: pd.DataFrame,
    factors: pd.DataFrame,
    residuals: pd.DataFrame,
    corrections: Corrections = DEFAULT_CORRECTIONS,
    half_life: int = 90,
) -> RiskEstimate:
    if half_life <= 0 or not factors.index.equals(residuals.index) or len(factors) < 2:
        raise ValueError("因子和特异收益需使用相同的交易日")
    days = pd.DatetimeIndex(factors.index)
    if not days.is_monotonic_increasing or days.has_duplicates:
        raise ValueError("日期必须严格递增")
    design, missing = exposures(raw)
    values = factors.loc[:, design.columns].tail(504).to_numpy(dtype=float)
    if not np.isfinite(values).all():
        raise ValueError("因子收益缺失")
    weights = 0.5 ** (np.arange(len(values) - 1, -1, -1) / half_life)
    weights /= weights.sum()
    centered = values - weights @ values
    covariance = (centered.T * weights) @ centered
    if corrections.newey_west:
        for lag in range(1, min(5, len(values))):
            cross = (centered[lag:].T * weights[lag:]) @ centered[:-lag]
            covariance += (1 - lag / 5) * (cross + cross.T)
    eigenvalues, vectors = np.linalg.eigh(covariance)
    eigenvalues = np.maximum(eigenvalues, 0)
    if corrections.eigen_adjust:
        eigenvalues = 0.95 * eigenvalues + 0.05 * eigenvalues.mean()
    covariance = (vectors * eigenvalues) @ vectors.T
    history = residuals.reindex(columns=design.index).tail(504)
    specific = history.ewm(halflife=half_life).var().iloc[-1]
    peer = (
        specific.groupby(raw["industry"], observed=True)
        .transform("median")
        .fillna(specific.median())
    )
    specific = specific.fillna(peer)
    if not np.isfinite(specific).all():
        raise ValueError("无有效特异风险估计")
    if corrections.bayes_shrink:
        reliability = history.count() / (history.count() + 60)
        specific = reliability * specific + (1 - reliability) * peer
    if corrections.vol_regime and len(values) >= 60:
        scale = np.clip(np.mean(centered[-20:] ** 2) / max(np.mean(centered**2), 1e-15), 0.5, 2)
        covariance *= scale
        specific *= scale
    degraded = len(days) < 480 or days[0] + pd.DateOffset(months=24) > days[-1]
    return RiskEstimate(
        design,
        pd.DataFrame(covariance, index=design.columns, columns=design.columns),
        specific,
        missing,
        bool(degraded),
        corrections,
    )


def attribution(
    model: RiskEstimate, weights: pd.Series, factors: pd.Series, returns: pd.Series
) -> dict[str, float]:
    if not weights.index.is_unique or not np.isfinite(weights).all():
        raise ValueError("无效权重")
    exposure = weights @ model.design.loc[weights.index]
    contributions = exposure * factors.loc[exposure.index]
    total = float(weights @ returns.loc[weights.index])
    if not np.isfinite(contributions).all() or not np.isfinite(total):
        raise ValueError("收益缺失")
    sector = float(contributions.filter(like="industry_").sum())
    style = float(contributions.sum()) - sector
    return {
        "style_and_country": style,
        "industry": sector,
        "specific": total - style - sector,
        "total": total,
    }


def residual_ic(values: pd.Series, forward: pd.Series, design: pd.DataFrame) -> float | None:
    sample = design.assign(signal=values, forward=forward).dropna()
    matrix = sample[design.columns].to_numpy()
    signal = sample["signal"].to_numpy()
    if len(signal) <= matrix.shape[1]:
        return None
    residual = signal - matrix @ np.linalg.lstsq(matrix, signal, rcond=None)[0]
    if np.std(residual) < 1e-12 or sample["forward"].nunique() < 2:
        return None
    forward_rank = pd.Series(sample["forward"]).rank()
    return float(pd.Series(residual, index=sample.index).rank().corr(forward_rank))


def bias_statistic(model: RiskEstimate, held_out: pd.DataFrame, seed: int = 42) -> float:
    names = list(model.design.index)
    actual = held_out.loc[:, names].to_numpy(dtype=float)
    if len(actual) < 2 or not np.isfinite(actual).all():
        raise ValueError("样本外收益不足")
    portfolios = np.random.default_rng(seed).dirichlet(np.ones(len(names)), size=200)
    exposure = portfolios @ model.design.to_numpy()
    variance = ((exposure @ model.covariance.to_numpy()) * exposure).sum(axis=1)
    variance += (portfolios**2) @ model.specific.to_numpy()
    if (variance <= 0).any():
        raise ValueError("预测风险为零")
    return float(np.mean(np.std(actual @ portfolios.T, axis=0, ddof=1) / np.sqrt(variance)))
