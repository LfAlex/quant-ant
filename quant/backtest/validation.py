"""验证九条执行器 + M2 三配置验收报告（详细设计 §8.4）。

九条：
1. 单因子 IC/分层/衰减（M1 已完成，这里复算并结构化）
2. 样本内(2007–2019)/样本外(2020–今)
3. Walk-forward：train 3y / test 1y 滚动
4. 参数高原：核心参数 ±20% 网格
5. 成本敏感性：佣金/滑点 ±50%
6. 多重检验：DSR + 随机标签 ×100（CSCV 方法论）
7. 牛熊分段：2015/2018/2020 至少三段
8. 容量测试：participation_cap 扫描
9. 压力情景：压力期回撤 ≤ 基准×1.2 或夏普 ≥ -0.5

M2 清单另含：锚点相关性（复跑票 19）、双引擎四语义（复跑票 20）、
任意历史日榜单血缘重放（复跑票 15）、三配置报告挂 strategy_config 版本。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import numpy as np
import pandas as pd
from psycopg.connection import Connection

from quant.backtest.anchor import AnchorResult
from quant.backtest.multiple_testing import (
    cpcv,
    permutation_test,
    sample_sharpe,
)
from quant.backtest.multiple_testing import (
    dsr as deflated_sharpe_ratio,
)
from quant.backtest.multiple_testing import (
    pbo as probability_of_backtest_overfitting,
)
from quant.backtest.performance import PerformanceCalculator
from quant.backtest.rqalpha_parity import ParityReport
from quant.backtest.store import record_backtest_run
from quant.backtest.strategy_runner import (
    FILL_FEASIBILITY,
    FILL_FEASIBILITY_NOTE,
    StrategyBacktestResult,
    StrategyRunSettings,
    prepare_bars,
    run_strategy_backtest,
)
from quant.core.jsonutil import jsonable
from quant.factor.diagnostics import compute_ic_stats
from quant.lineage import compute_dict_hash
from quant.strategy.config import SavedStrategy, StrategyConfig
from quant.strategy.engine import ConfigurableStrategy, signals_to_dicts

VALIDATION_KEYS = (
    "single_factor",
    "in_out_sample",
    "walk_forward",
    "parameter_plateau",
    "cost_sensitivity",
    "multiple_testing",
    "regime_split",
    "capacity",
    "stress",
)
_STATUSES = ("pass", "warn", "fail")


def _as_date(value: date | pd.Timestamp | str) -> date:
    if isinstance(value, date) and not isinstance(value, pd.Timestamp):
        return value
    return cast(date, pd.Timestamp(value).date())


def _add_years(value: date, years: int) -> date:
    try:
        return value.replace(year=value.year + years)
    except ValueError:
        return value.replace(year=value.year + years, day=28)


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", value, flags=re.UNICODE)
    return cleaned.strip("_") or "strategy"


@dataclass(frozen=True)
class Regime:
    """牛熊/压力分段。"""

    key: str
    label: str
    start: date
    end: date


DEFAULT_REGIMES = (
    Regime("2015", "2015 杠杆牛与股灾", date(2015, 1, 5), date(2015, 12, 31)),
    Regime("2018", "2018 单边熊市", date(2018, 1, 2), date(2018, 12, 28)),
    Regime("2020", "2020 疫情冲击与结构市", date(2020, 1, 2), date(2020, 12, 31)),
)


@dataclass(frozen=True)
class StrategyVersionRef:
    """报告挂接的 strategy_config 版本。"""

    strategy_id: int
    version: int
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "version": self.version,
            "config_hash": self.config_hash,
        }

    @classmethod
    def from_saved(cls, saved: SavedStrategy) -> StrategyVersionRef:
        return cls(
            strategy_id=saved.strategy_id,
            version=saved.version,
            config_hash=saved.config_hash,
        )


@dataclass(frozen=True)
class GateEvidence:
    """外部 gate 的复跑结论（锚点 / 双引擎语义）。"""

    passed: bool
    summary: str
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "summary": self.summary,
            "metrics": jsonable(dict(self.metrics)),
        }


def anchor_gate_evidence(result: AnchorResult) -> GateEvidence:
    """把票 19 锚点结果转为 M2 gate 证据。"""
    return GateEvidence(
        passed=bool(result.passed),
        summary=(
            f"锚点相关性 {result.correlation:.4f}（阈值 {result.config.correlation_threshold:.2f}）"
        ),
        metrics={
            "correlation": result.correlation,
            "threshold": result.config.correlation_threshold,
            "primary_suspect": result.diagnostics.primary_suspect,
            "start": result.config.start,
            "end": result.config.end,
        },
    )


def parity_gate_evidence(report: ParityReport) -> GateEvidence:
    """把票 20 双引擎语义结果转为 M2 gate 证据。"""
    return GateEvidence(
        passed=bool(report.passed and report.required_behaviors_covered),
        summary=(
            f"{len(report.checks)} 条信号对照，差异 {len(report.differences)} 条，"
            f"四语义{'覆盖' if report.required_behaviors_covered else '未覆盖'}"
        ),
        metrics={
            "checks": len(report.checks),
            "differences": len(report.differences),
            "behaviors": report.behavior_summary,
            "rqalpha_benchmark_configured": report.rqalpha_benchmark_configured,
        },
    )


@dataclass(frozen=True)
class ValidationSettings:
    """验证九条参数。"""

    start: date
    end: date
    oos_start: date | None = None
    initial_cash: float = 1_000_000.0
    lot_size: int = 100
    fee: float = 1.0
    stamp: float = 0.0005
    slippage: float = 0.001
    participation_cap: float = 0.1
    deal: Literal["T1_open", "current_bar"] = "T1_open"
    impact_coef: float = 0.05
    max_impact: float = 0.02
    risk_free_rate: float = 0.03
    rebalance: str = "monthly"
    walk_forward_train_years: int = 3
    walk_forward_test_years: int = 1
    walk_forward_top_n_offsets: tuple[float, ...] = (0.8, 1.0, 1.2)
    max_walk_forward_folds: int | None = None
    plateau_offsets: tuple[float, ...] = (0.8, 1.0, 1.2)
    cost_multipliers: tuple[float, ...] = (0.5, 1.0, 1.5)
    capacity_caps: tuple[float, ...] = (0.01, 0.05, 0.1, 0.3)
    random_labels: int = 100
    cscv_blocks: int = 8
    stress_drawdown_limit: float = 1.2
    stress_sharpe_floor: float = -0.5
    regimes: tuple[Regime, ...] = DEFAULT_REGIMES
    factor_horizons: tuple[int, ...] = (1, 5, 20)
    seed: int = 42

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError(f"验证开始日 {self.start} 晚于结束日 {self.end}")
        if self.walk_forward_train_years <= 0 or self.walk_forward_test_years <= 0:
            raise ValueError("walk-forward 训练/测试窗口必须为正")
        if self.random_labels < 0:
            raise ValueError("random_labels 不能为负")
        if self.cscv_blocks < 2 or self.cscv_blocks % 2:
            raise ValueError("cscv_blocks 必须为 ≥2 的偶数")
        if not self.stress_drawdown_limit > 0:
            raise ValueError("stress_drawdown_limit 必须为正")
        if self.rebalance not in ("daily", "weekly", "monthly"):
            raise ValueError(f"未知调仓频率 {self.rebalance!r}")

    @classmethod
    def from_config(
        cls,
        config: StrategyConfig,
        *,
        start: date,
        end: date,
        **overrides: Any,
    ) -> ValidationSettings:
        """以配置的回测参数为基线创建验证参数。"""
        bt = config.backtest
        params: dict[str, Any] = {
            "start": start,
            "end": end,
            "initial_cash": bt.initial_cash,
            "fee": bt.fee,
            "stamp": bt.stamp,
            "slippage": bt.slippage,
            "participation_cap": bt.participation_cap,
            "deal": bt.deal,
        }
        params.update(overrides)
        return cls(**params)

    @property
    def resolved_oos_start(self) -> date:
        if self.oos_start is not None:
            return self.oos_start
        candidate = date(2020, 1, 1)
        if self.start < candidate < self.end:
            return candidate
        return self.start + (self.end - self.start) / 2


@dataclass
class ValidationData:
    """验证所需的全量本地数据（一次准备，多次复用）。"""

    factor_panels: Mapping[str, pd.DataFrame]
    meta: pd.DataFrame
    bars: pd.DataFrame
    benchmark: pd.Series | pd.DataFrame
    forward_returns: pd.DataFrame | None = None


@dataclass
class ValidationCheck:
    """单条验证结论。"""

    key: str
    title: str
    status: str
    summary: str
    metrics: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in _STATUSES:
            raise ValueError(f"未知验证状态 {self.status!r}")

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "key": self.key,
                "title": self.title,
                "status": self.status,
                "summary": self.summary,
                "metrics": self.metrics,
                "details": self.details,
            }
        )


@dataclass
class M2Check:
    """M2 验收清单项。"""

    key: str
    title: str
    passed: bool
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "key": self.key,
                "title": self.title,
                "passed": self.passed,
                "summary": self.summary,
                "details": self.details,
            }
        )


# ---- 基础工具 ----


def _build_strategy(config: StrategyConfig, data: ValidationData) -> ConfigurableStrategy:
    constraints = list(config.filters.factor_min) + list(config.filters.factor_max)
    required = list(dict.fromkeys([*config.factor_names, *constraints]))
    missing = [name for name in required if name not in data.factor_panels]
    if missing:
        raise ValueError(f"缺少因子面板 {missing}，无法构建策略 {config.name}")
    return ConfigurableStrategy(
        config,
        factor_panels={name: data.factor_panels[name] for name in required},
        meta=data.meta,
        forward_returns=data.forward_returns,
    )


def _run_settings(
    settings: ValidationSettings,
    *,
    start: date | None = None,
    end: date | None = None,
    fee_scale: float = 1.0,
    slippage_scale: float = 1.0,
    participation_cap: float | None = None,
) -> StrategyRunSettings:
    return StrategyRunSettings(
        start=start or settings.start,
        end=end or settings.end,
        initial_cash=settings.initial_cash,
        lot_size=settings.lot_size,
        fee=settings.fee * fee_scale,
        stamp=settings.stamp,
        slippage=settings.slippage * slippage_scale,
        participation_cap=(
            participation_cap if participation_cap is not None else settings.participation_cap
        ),
        deal=settings.deal,
        impact_coef=settings.impact_coef,
        max_impact=settings.max_impact,
        risk_free_rate=settings.risk_free_rate,
    )


def _run(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
    *,
    start: date | None = None,
    end: date | None = None,
    fee_scale: float = 1.0,
    slippage_scale: float = 1.0,
    participation_cap: float | None = None,
) -> StrategyBacktestResult:
    strategy = _build_strategy(config, data)
    run_settings = _run_settings(
        settings,
        start=start,
        end=end,
        fee_scale=fee_scale,
        slippage_scale=slippage_scale,
        participation_cap=participation_cap,
    )
    return run_strategy_backtest(
        strategy,
        data.bars,
        data.benchmark,
        run_settings,
        rebalance=settings.rebalance,
    )


def _override_config(
    config: StrategyConfig,
    *,
    top_n: int | None = None,
    max_weight: float | None = None,
) -> StrategyConfig:
    payload = config.to_dict()
    selection = payload.setdefault("selection", {})
    if top_n is not None:
        selection["top_n"] = int(top_n)
    if max_weight is not None:
        selection["max_weight"] = float(max_weight)
    return StrategyConfig.from_dict(payload)


def _close_pivot(
    bars: pd.DataFrame,
    start: date,
    end: date,
) -> pd.DataFrame:
    frame = prepare_bars(bars)
    start_ts, end_ts = pd.Timestamp(start), pd.Timestamp(end)
    frame = frame[(frame["trade_date"] >= start_ts) & (frame["trade_date"] <= end_ts)]
    pivot = frame.pivot_table(index="trade_date", columns="symbol", values="close", aggfunc="last")
    pivot.columns = pd.Index([str(col) for col in pivot.columns], name="symbol")
    return cast(pd.DataFrame, pivot.sort_index())


def _normalized_panel(panel: pd.DataFrame) -> pd.DataFrame:
    result = panel.copy()
    index = cast(Any, pd.DatetimeIndex(pd.to_datetime(result.index)))
    result.index = cast(pd.DatetimeIndex, index.normalize())
    result.columns = pd.Index([str(col) for col in result.columns], name="symbol")
    result = result[~result.index.duplicated(keep="last")].sort_index()
    return cast(pd.DataFrame, result.sort_index(axis=1))


def _rank_ic_series(factor: pd.DataFrame, forward: pd.DataFrame) -> pd.Series:
    """按日截面 Spearman IC（先排名再向量化算 Pearson）。"""
    dates = factor.index.intersection(forward.index)
    columns = factor.columns.intersection(forward.columns)
    if len(dates) == 0 or len(columns) < 3:
        return pd.Series(dtype=float)
    left = factor.loc[dates, columns].apply(pd.to_numeric, errors="coerce")
    right = forward.loc[dates, columns].apply(pd.to_numeric, errors="coerce")
    valid = left.notna() & right.notna()
    left = left.where(valid)
    right = right.where(valid)
    n_obs = valid.sum(axis=1)
    left_rank = cast(pd.DataFrame, left.rank(axis=1, method="average"))
    right_rank = cast(pd.DataFrame, right.rank(axis=1, method="average"))
    left_rank = left_rank.sub(left_rank.mean(axis=1), axis=0)
    right_rank = right_rank.sub(right_rank.mean(axis=1), axis=0)
    numerator = (left_rank * right_rank).sum(axis=1)
    denominator = np.sqrt(
        (left_rank * left_rank).sum(axis=1) * (right_rank * right_rank).sum(axis=1)
    )
    ic = numerator / denominator
    ic = ic.where((n_obs >= 3) & (denominator > 0))
    return cast(pd.Series, ic.rename("IC"))


def _quantile_spread(
    factor: pd.DataFrame,
    forward: pd.DataFrame,
    *,
    quantiles: int = 5,
) -> float:
    """月频抽样的多空分层收益（Top 组减 Bottom 组）。"""
    dates = factor.index.intersection(forward.index)
    columns = factor.columns.intersection(forward.columns)
    if len(dates) == 0 or len(columns) < quantiles * 2:
        return 0.0
    left = factor.loc[dates, columns].apply(pd.to_numeric, errors="coerce")
    right = forward.loc[dates, columns].apply(pd.to_numeric, errors="coerce")
    sampled = (
        pd.Series(dates, index=dates)
        .groupby(cast(pd.DatetimeIndex, pd.Index(dates)).to_period("M"))
        .min()
    )
    spreads: list[float] = []
    for raw_ts in sampled.to_list():
        ts = pd.Timestamp(raw_ts)
        row = pd.concat([left.loc[ts], right.loc[ts]], axis=1).dropna()
        if len(row) < quantiles * 2 or row.iloc[:, 0].nunique() < quantiles:
            continue
        groups = cast(
            pd.Series,
            pd.qcut(row.iloc[:, 0], q=quantiles, labels=False, duplicates="drop"),
        )
        if groups.nunique() < 2:
            continue
        top = cast(pd.Series, row.iloc[:, 1][groups == groups.max()]).mean()
        bottom = cast(pd.Series, row.iloc[:, 1][groups == groups.min()]).mean()
        if bool(pd.notna(top)) and bool(pd.notna(bottom)):
            spreads.append(float(top - bottom))
    return float(np.mean(spreads)) if spreads else 0.0


def _benchmark_drawdown(returns: pd.Series) -> float:
    nav = (1.0 + returns.fillna(0.0)).cumprod()
    drawdown = nav / nav.cummax() - 1.0
    value = drawdown.min()
    return float(value) if pd.notna(value) else 0.0


def _sharpe(returns: pd.Series, risk_free_rate: float = 0.03) -> float:
    return PerformanceCalculator(risk_free_rate=risk_free_rate).calculate_sharpe_ratio(returns)


def _pbo_cscv(returns: pd.DataFrame, n_blocks: int) -> tuple[float, int] | None:
    """兼容旧调用：委托公共 PBO 实现。"""
    result = probability_of_backtest_overfitting(returns, n_blocks=n_blocks)
    if result.status != "ok" or result.value is None:
        return None
    return result.value, int(result.details["combinations"])


# ---- 九条 ----


def _check_single_factor(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
) -> ValidationCheck:
    close = _close_pivot(data.bars, settings.start, settings.end)
    forward = close.pct_change(fill_method=None).shift(-1)
    details: dict[str, Any] = {}
    computed = 0
    for factor in config.factors:
        panel = _normalized_panel(data.factor_panels[factor.name])
        ic = _rank_ic_series(panel, forward)
        stats = compute_ic_stats(ic)
        decay: dict[str, float] = {}
        for horizon in settings.factor_horizons:
            horizon_forward = close.pct_change(horizon, fill_method=None).shift(-horizon)
            horizon_stats = compute_ic_stats(_rank_ic_series(panel, horizon_forward))
            decay[str(horizon)] = float(horizon_stats.ic_mean)
        spread = _quantile_spread(panel, forward)
        if stats.n_periods > 0:
            computed += 1
        details[factor.name] = {
            "weight": factor.weight,
            "preprocess": list(factor.pre),
            "ic_mean": float(stats.ic_mean),
            "ic_std": float(stats.ic_std),
            "ic_ir": float(stats.ir),
            "ic_positive_ratio": float(stats.ic_positive_ratio),
            "n_periods": int(stats.n_periods),
            "decay_ic": decay,
            "top_bottom_spread": spread,
        }
    total = len(config.factors)
    if computed == total:
        status = "pass"
    elif computed > 0:
        status = "warn"
    else:
        status = "fail"
    return ValidationCheck(
        key="single_factor",
        title="单因子 IC/分层/衰减",
        status=status,
        summary=f"已计算 {computed}/{total} 个因子的 RankIC、分位多空与衰减",
        metrics={
            "factors": total,
            "computed": computed,
            "ic_mean": {name: values["ic_mean"] for name, values in details.items()},
        },
        details=details,
    )


def _check_in_out_sample(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
) -> ValidationCheck:
    split = settings.resolved_oos_start
    if not settings.start < split <= settings.end:
        return ValidationCheck(
            key="in_out_sample",
            title="样本内/样本外",
            status="fail",
            summary=f"切分日 {split} 不在验证区间内",
            metrics={"split": split},
        )
    in_end = split - timedelta(days=1)
    try:
        in_sample = _run(config, data, settings, end=in_end)
        out_sample = _run(config, data, settings, start=split)
    except ValueError as exc:
        return ValidationCheck(
            key="in_out_sample",
            title="样本内/样本外",
            status="fail",
            summary=f"样本切分回测失败：{exc}",
            metrics={"split": split},
        )
    status = "pass" if len(in_sample.nav) >= 2 and len(out_sample.nav) >= 2 else "warn"
    return ValidationCheck(
        key="in_out_sample",
        title="样本内/样本外",
        status=status,
        summary=(
            f"样本内 {settings.start}~{in_end} 年化 "
            f"{in_sample.metrics.annualized_return:.2%}；样本外 {split}~{settings.end} 年化 "
            f"{out_sample.metrics.annualized_return:.2%}"
        ),
        metrics={
            "split": split,
            "in_sample": in_sample.metrics_dict(),
            "out_sample": out_sample.metrics_dict(),
        },
        details={
            "in_sample_range": [settings.start.isoformat(), in_end.isoformat()],
            "out_sample_range": [split.isoformat(), settings.end.isoformat()],
        },
    )


@dataclass(frozen=True)
class _Fold:
    train_start: date
    train_end: date
    test_start: date
    test_end: date


def _walk_forward_folds(settings: ValidationSettings) -> list[_Fold]:
    folds: list[_Fold] = []
    cursor = settings.start
    while cursor <= settings.end:
        train_end = _add_years(cursor, settings.walk_forward_train_years)
        if train_end > settings.end:
            break
        test_end = min(
            _add_years(train_end, settings.walk_forward_test_years) - timedelta(days=1),
            settings.end,
        )
        if test_end < train_end:
            break
        folds.append(_Fold(cursor, train_end - timedelta(days=1), train_end, test_end))
        if (
            settings.max_walk_forward_folds is not None
            and len(folds) >= settings.max_walk_forward_folds
        ):
            break
        cursor = _add_years(cursor, settings.walk_forward_test_years)
    return folds


def _check_walk_forward(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
) -> ValidationCheck:
    folds = _walk_forward_folds(settings)
    if not folds:
        return ValidationCheck(
            key="walk_forward",
            title="Walk-forward",
            status="warn",
            summary="区间不足以形成 3y train / 1y test 滚动窗口",
            metrics={"folds": 0},
        )
    candidates = sorted(
        {
            max(1, int(round(config.selection.top_n * offset)))
            for offset in settings.walk_forward_top_n_offsets
        }
    )
    records: list[dict[str, Any]] = []
    test_returns: list[pd.Series] = []
    for fold in folds:
        best_top_n = candidates[0]
        best_result: StrategyBacktestResult | None = None
        best_score: tuple[float, float] | None = None
        for top_n in candidates:
            variant = _override_config(config, top_n=top_n)
            try:
                result = _run(
                    variant,
                    data,
                    settings,
                    start=fold.train_start,
                    end=fold.train_end,
                )
            except ValueError:
                continue
            score = (result.metrics.sharpe_ratio, result.metrics.annualized_return)
            if best_score is None or score > best_score:
                best_score = score
                best_top_n = top_n
                best_result = result
        if best_result is None:
            continue
        try:
            test_result = _run(
                _override_config(config, top_n=best_top_n),
                data,
                settings,
                start=fold.test_start,
                end=fold.test_end,
            )
        except ValueError:
            continue
        test_returns.append(test_result.daily_returns)
        records.append(
            {
                "train_range": [fold.train_start.isoformat(), fold.train_end.isoformat()],
                "test_range": [fold.test_start.isoformat(), fold.test_end.isoformat()],
                "chosen_top_n": best_top_n,
                "candidates": candidates,
                "train_sharpe": float(best_result.metrics.sharpe_ratio),
                "test_return": float(test_result.metrics.total_return),
                "test_sharpe": float(test_result.metrics.sharpe_ratio),
                "test_fills": test_result.fills,
            }
        )
    if not records:
        return ValidationCheck(
            key="walk_forward",
            title="Walk-forward",
            status="fail",
            summary="滚动窗口内没有可执行的回测",
            metrics={"folds": len(folds)},
        )
    combined = pd.concat(test_returns).sort_index()
    mean_test_sharpe = _sharpe(combined, settings.risk_free_rate)
    positive = sum(1 for record in records if record["test_return"] > 0)
    status = "pass" if mean_test_sharpe > 0 else "warn"
    return ValidationCheck(
        key="walk_forward",
        title="Walk-forward",
        status=status,
        summary=(
            f"{len(records)} 折滚动，样本外合并夏普 {mean_test_sharpe:.2f}，"
            f"{positive}/{len(records)} 折正收益"
        ),
        metrics={
            "folds_completed": len(records),
            "mean_test_sharpe": mean_test_sharpe,
            "positive_folds": positive,
            "chosen_top_n": [record["chosen_top_n"] for record in records],
        },
        details={"folds": records},
    )


@dataclass
class _PlateauRun:
    top_n: int
    max_weight: float
    result: StrategyBacktestResult


def _check_parameter_plateau(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
    base: StrategyBacktestResult,
) -> tuple[ValidationCheck, list[_PlateauRun]]:
    base_top_n = config.selection.top_n
    base_max_weight = config.selection.max_weight
    runs: list[_PlateauRun] = [_PlateauRun(base_top_n, base_max_weight, base)]
    seen = {(base_top_n, round(base_max_weight, 6))}
    for top_offset in settings.plateau_offsets:
        for weight_offset in settings.plateau_offsets:
            top_n = min(500, max(1, int(round(base_top_n * top_offset))))
            max_weight = min(1.0, round(base_max_weight * weight_offset, 6))
            key = (top_n, max_weight)
            if key in seen or max_weight <= 0:
                continue
            seen.add(key)
            variant = _override_config(config, top_n=top_n, max_weight=max_weight)
            try:
                result = _run(variant, data, settings)
            except ValueError:
                continue
            runs.append(_PlateauRun(top_n, max_weight, result))
    if len(runs) < 2:
        return (
            ValidationCheck(
                key="parameter_plateau",
                title="参数高原",
                status="fail",
                summary="参数网格没有产生可比较的变体",
                metrics={"variants": len(runs)},
            ),
            runs,
        )
    base_sharpe = float(base.metrics.sharpe_ratio)
    threshold = 0.8 * base_sharpe if base_sharpe > 0 else base_sharpe - 0.2
    neighbors = [run.result.metrics.sharpe_ratio for run in runs[1:]]
    retained = sum(1 for value in neighbors if value >= threshold)
    retention = retained / len(neighbors) if neighbors else 0.0
    status = "pass" if retention >= 0.6 else "warn"
    variants = [
        {
            "top_n": run.top_n,
            "max_weight": run.max_weight,
            "annualized_return": float(run.result.metrics.annualized_return),
            "sharpe": float(run.result.metrics.sharpe_ratio),
            "max_drawdown": float(run.result.metrics.max_drawdown),
        }
        for run in runs
    ]
    return (
        ValidationCheck(
            key="parameter_plateau",
            title="参数高原",
            status=status,
            summary=(
                f"{len(runs)} 个参数组合，{retained}/{len(neighbors)} 个邻域变体保留 "
                f"≥{threshold:.2f} 夏普（{retention:.0%}）"
            ),
            metrics={
                "variants": len(runs),
                "base_sharpe": base_sharpe,
                "sharpe_min": float(min(neighbors)) if neighbors else base_sharpe,
                "sharpe_max": float(max(neighbors)) if neighbors else base_sharpe,
                "retention_ratio": retention,
            },
            details={"variants": variants},
        ),
        runs,
    )


def _check_cost_sensitivity(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
    base: StrategyBacktestResult,
) -> ValidationCheck:
    runs: dict[str, StrategyBacktestResult] = {}
    for multiplier in settings.cost_multipliers:
        if math.isclose(multiplier, 1.0):
            runs[f"{multiplier:g}x"] = base
            continue
        try:
            runs[f"{multiplier:g}x"] = _run(
                config,
                data,
                settings,
                fee_scale=multiplier,
                slippage_scale=multiplier,
            )
        except ValueError:
            continue
    if not runs:
        return ValidationCheck(
            key="cost_sensitivity",
            title="成本敏感性",
            status="fail",
            summary="成本扰动回测全部失败",
        )
    high_key = f"{max(settings.cost_multipliers):g}x"
    low_key = f"{min(settings.cost_multipliers):g}x"
    high = runs.get(high_key, base)
    low = runs.get(low_key, base)
    metrics = {
        key: {
            "annualized_return": float(result.metrics.annualized_return),
            "sharpe": float(result.metrics.sharpe_ratio),
            "final_nav": result.final_nav,
        }
        for key, result in runs.items()
    }
    status = "pass" if len(runs) == len(set(settings.cost_multipliers)) else "warn"
    return ValidationCheck(
        key="cost_sensitivity",
        title="成本敏感性",
        status=status,
        summary=(
            f"佣金/滑点 {low_key}~{high_key}：年化 "
            f"{low.metrics.annualized_return:.2%} → {high.metrics.annualized_return:.2%}"
        ),
        metrics={
            "base_annualized_return": float(base.metrics.annualized_return),
            "high_cost_annualized_return": float(high.metrics.annualized_return),
            "degradation": float(base.metrics.annualized_return - high.metrics.annualized_return),
            "runs": metrics,
        },
    )


def _monthly_signal_dates(
    strategy: ConfigurableStrategy,
    settings: ValidationSettings,
) -> list[date]:
    days = [day for day in strategy.trade_dates if settings.start <= day <= settings.end]
    if not days:
        return []
    series = pd.Series(days, index=pd.DatetimeIndex(pd.to_datetime(days)))
    index = cast(pd.DatetimeIndex, series.index)
    if settings.rebalance == "weekly":
        grouped = series.groupby(index.to_period("W")).min()
    elif settings.rebalance == "daily":
        return days
    else:
        grouped = series.groupby(index.to_period("M")).min()
    return sorted(_as_date(value) for value in grouped.to_list())


def _label_permutation_returns(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
    base: StrategyBacktestResult,
) -> list[pd.Series]:
    """标签置换对照：保持持仓、成本与股票池，只打乱逐日前瞻收益标签。"""
    if settings.random_labels <= 0:
        return []
    close = _close_pivot(data.bars, settings.start, settings.end)
    if close.empty:
        return []
    returns = close.pct_change(fill_method=None)
    strategy = _build_strategy(config, data)
    signal_days = _monthly_signal_dates(strategy, settings)
    trading_days = close.index
    positions = {ts: i for i, ts in enumerate(trading_days)}

    weights = pd.DataFrame(0.0, index=trading_days, columns=close.columns)
    previous: dict[str, float] = {}
    for signal_day in signal_days:
        try:
            signals = strategy.generate_signals(signal_day, previous_weights=previous)
        except ValueError:
            continue
        previous = {signal.symbol: signal.weight for signal in signals}
        signal_ts = cast(pd.Timestamp, pd.Timestamp(signal_day))
        if signal_ts not in positions:
            continue
        if settings.deal == "current_bar":
            fill_ts = signal_ts
        else:
            next_index = positions[signal_ts] + 1
            if next_index >= len(trading_days):
                continue
            fill_ts = cast(pd.Timestamp, trading_days[next_index])
        weights.loc[fill_ts] = 0.0
        for signal in signals:
            if signal.symbol in weights.columns:
                weights.at[fill_ts, signal.symbol] = signal.weight
    weights = weights.ffill().fillna(0.0)

    result = permutation_test(
        base.daily_returns,
        weights,
        returns,
        n_permutations=settings.random_labels,
        seed=settings.seed,
        mode="labels",
        risk_free_rate=settings.risk_free_rate,
    )
    null_returns = result.details.get("null_returns")
    if null_returns is None:
        return []
    index = pd.Series(base.daily_returns, dtype=float).dropna().index
    return [
        pd.Series(null_returns[:, column], index=index, name=f"label_{column}")
        for column in range(null_returns.shape[1])
    ]


def _check_multiple_testing(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
    base: StrategyBacktestResult,
    plateau_runs: list[_PlateauRun],
) -> ValidationCheck:
    permutation_returns = _label_permutation_returns(config, data, settings, base)
    permutation_sharpes = [
        _sharpe(series, settings.risk_free_rate) for series in permutation_returns
    ]
    actual_sharpe = float(base.metrics.sharpe_ratio)
    if permutation_sharpes:
        p_value = (1 + sum(value >= actual_sharpe for value in permutation_sharpes)) / (
            len(permutation_sharpes) + 1
        )
        random_mean = float(np.mean(permutation_sharpes))
        random_p95 = float(np.percentile(permutation_sharpes, 95))
    else:
        p_value = None
        random_mean = None
        random_p95 = None

    candidate_columns: dict[str, pd.Series] = {"base": base.daily_returns}
    for index, run in enumerate(plateau_runs[1:], start=1):
        candidate_columns[f"plateau_{index}"] = run.result.daily_returns
    for index, series in enumerate(permutation_returns):
        candidate_columns[f"permutation_{index}"] = series
    matrix = pd.concat(candidate_columns, axis=1)
    trial_sharpes: list[float] = []
    for series in candidate_columns.values():
        value = sample_sharpe(series, risk_free_rate=settings.risk_free_rate)
        if value is not None:
            trial_sharpes.append(value)
    candidate_trials = len(trial_sharpes)

    cpcv_result = cpcv(base.daily_returns, n_blocks=6, max_paths=20, seed=settings.seed)
    if cpcv_result.status == "ok":
        cpcv_trials = list(cpcv_result.details["path_sharpes_daily"])
        path_returns = pd.DataFrame(
            {
                f"cpcv_{index}": pd.Series(path)
                for index, path in enumerate(cpcv_result.details["path_returns"])
            }
        )
        dsr_result = deflated_sharpe_ratio(
            base.daily_returns,
            cpcv_trials,
            trial_returns=path_returns,
            risk_free_rate=settings.risk_free_rate,
        )
    else:
        dsr_result = deflated_sharpe_ratio(
            base.daily_returns,
            trial_sharpes,
            trial_returns=matrix,
            risk_free_rate=settings.risk_free_rate,
        )
    dsr = dsr_result.value
    n_eff = dsr_result.details.get("n_eff")
    dsr_n_eff = dsr_result.details.get("dsr_n_eff")
    dsr_n_trials = dsr_result.details.get("n_trials")

    pbo_result = probability_of_backtest_overfitting(matrix, n_blocks=settings.cscv_blocks)
    pbo = pbo_result.value
    combinations_count = int(pbo_result.details.get("combinations") or 0)

    dsr_pass = dsr is not None and dsr >= 0.95
    label_pass = p_value is not None and p_value <= 0.05
    status = "pass" if dsr_pass and label_pass else "warn"
    dsr_text = f"DSR {dsr:.3f}" if dsr is not None else "DSR 不可判定"
    return ValidationCheck(
        key="multiple_testing",
        title="多重检验（DSR + 标签置换 + CSCV）",
        status=status,
        summary=(
            f"{dsr_text}，标签置换 p={p_value:.3f}"
            if p_value is not None
            else f"{dsr_text}，未执行标签置换"
        )
        + (f"，CSCV PBO {pbo:.3f}" if pbo is not None else ""),
        metrics={
            "actual_sharpe": actual_sharpe,
            "n_trials": candidate_trials,
            "candidate_trials": candidate_trials,
            "dsr_n_trials": dsr_n_trials,
            "n_eff": n_eff,
            "n_random_labels": len(permutation_returns),
            "dsr": dsr,
            "dsr_n_eff": dsr_n_eff,
            "p_value": p_value,
            "random_mean_sharpe": random_mean,
            "random_p95_sharpe": random_p95,
            "cpcv_paths": cpcv_result.details.get("n_paths", 0),
            "cpcv_median_sharpe": cpcv_result.details.get("median"),
            "cpcv_p05_sharpe": cpcv_result.details.get("p05"),
            "cpcv_p95_sharpe": cpcv_result.details.get("p95"),
            "cpcv_positive_ratio": cpcv_result.details.get("positive_ratio"),
            "cpcv_sampled_paths": cpcv_result.details.get("sampled_paths"),
            "cscv_pbo": pbo,
            "cscv_combinations": combinations_count,
        },
        details={
            "method": (
                "CPCV 路径分布 + PSR/DSR（N_trial 与 N_eff 双口径）+ 逐日前瞻标签置换 + CSCV"
            ),
            "status_rule": "DSR≥0.95（CPCV 分布口径）且标签置换 p≤0.05 为 pass，否则 warn",
        },
    )


@dataclass
class _RegimeRun:
    regime: Regime
    result: StrategyBacktestResult
    benchmark_drawdown: float
    strategy_drawdown: float


def _regime_runs(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
) -> list[_RegimeRun]:
    runs: list[_RegimeRun] = []
    for regime in settings.regimes:
        start = max(regime.start, settings.start)
        end = min(regime.end, settings.end)
        if end <= start or (end - start).days < 7:
            continue
        try:
            result = _run(config, data, settings, start=start, end=end)
        except ValueError:
            continue
        if len(result.nav) < 2:
            continue
        runs.append(
            _RegimeRun(
                regime=regime,
                result=result,
                benchmark_drawdown=_benchmark_drawdown(result.benchmark_returns),
                strategy_drawdown=float(result.metrics.max_drawdown),
            )
        )
    return runs


def _check_regime_split(runs: list[_RegimeRun]) -> ValidationCheck:
    if not runs:
        return ValidationCheck(
            key="regime_split",
            title="牛熊分段",
            status="fail",
            summary="验证区间与预设 2015/2018/2020 分段均无交集",
            metrics={"segments": 0},
        )
    details = {
        run.regime.key: {
            "label": run.regime.label,
            "start": run.regime.start,
            "end": run.regime.end,
            "return": float(run.result.metrics.total_return),
            "sharpe": float(run.result.metrics.sharpe_ratio),
            "max_drawdown": run.strategy_drawdown,
            "benchmark_return": float(
                (1.0 + run.result.benchmark_returns.fillna(0.0)).prod() - 1.0
            ),
        }
        for run in runs
    }
    status = "pass" if len(runs) >= 3 else "warn"
    return ValidationCheck(
        key="regime_split",
        title="牛熊分段",
        status=status,
        summary=f"覆盖 {len(runs)} 段（{', '.join(run.regime.key for run in runs)}）",
        metrics={
            "segments": len(runs),
            "returns": {run.regime.key: float(run.result.metrics.total_return) for run in runs},
        },
        details=details,
    )


def _check_capacity(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
    base: StrategyBacktestResult,
) -> ValidationCheck:
    runs: dict[str, StrategyBacktestResult] = {}
    for cap in settings.capacity_caps:
        if math.isclose(cap, settings.participation_cap):
            runs[f"{cap:g}"] = base
            continue
        try:
            runs[f"{cap:g}"] = _run(config, data, settings, participation_cap=cap)
        except ValueError:
            continue
    if not runs:
        return ValidationCheck(
            key="capacity",
            title="容量测试",
            status="fail",
            summary="参与率扫描全部失败",
            metrics={"caps": len(settings.capacity_caps)},
        )
    status = "pass" if len(runs) == len(settings.capacity_caps) else "warn"
    details = {
        key: {
            "annualized_return": float(result.metrics.annualized_return),
            "sharpe": float(result.metrics.sharpe_ratio),
            "turnover": float(result.metrics.turnover),
            "fills": result.fills,
            "blocked": dict(result.blocked),
        }
        for key, result in runs.items()
    }
    lowest = runs.get(f"{min(settings.capacity_caps):g}")
    return ValidationCheck(
        key="capacity",
        title="容量测试",
        status=status,
        summary=(
            f"参与率上限 {min(settings.capacity_caps):g}~{max(settings.capacity_caps):g}，"
            f"最低上限成交 {lowest.fills if lowest else 0} 笔"
        ),
        metrics={
            "caps": len(runs),
            "lowest_cap_fills": lowest.fills if lowest else 0,
            "lowest_cap_sharpe": (
                float(lowest.metrics.sharpe_ratio) if lowest is not None else None
            ),
        },
        details=details,
    )


def _check_stress(
    runs: list[_RegimeRun],
    base: StrategyBacktestResult,
    settings: ValidationSettings,
) -> ValidationCheck:
    if runs:
        stress = min(runs, key=lambda item: item.benchmark_drawdown)
        strategy_drawdown = stress.strategy_drawdown
        benchmark_drawdown = stress.benchmark_drawdown
        sharpe = float(stress.result.metrics.sharpe_ratio)
        period = f"{stress.regime.label}（{stress.regime.key}）"
    else:
        strategy_drawdown = float(base.metrics.max_drawdown)
        benchmark_drawdown = _benchmark_drawdown(base.benchmark_returns)
        sharpe = float(base.metrics.sharpe_ratio)
        period = "全区间（无预设分段数据）"
    drawdown_pass = strategy_drawdown >= settings.stress_drawdown_limit * benchmark_drawdown
    sharpe_pass = sharpe >= settings.stress_sharpe_floor
    passed = drawdown_pass or sharpe_pass
    return ValidationCheck(
        key="stress",
        title="压力情景",
        status="pass" if passed else "fail",
        summary=(
            f"{period}：策略回撤 {strategy_drawdown:.2%}，基准回撤 {benchmark_drawdown:.2%}，"
            f"夏普 {sharpe:.2f}；"
            f"{'回撤约束达标' if drawdown_pass else '回撤约束未达标'}"
            f"、{'夏普下限达标' if sharpe_pass else '夏普下限未达标'}"
        ),
        metrics={
            "period": period,
            "strategy_drawdown": strategy_drawdown,
            "benchmark_drawdown": benchmark_drawdown,
            "stress_sharpe": sharpe,
            "drawdown_limit": settings.stress_drawdown_limit,
            "sharpe_floor": settings.stress_sharpe_floor,
            "drawdown_pass": drawdown_pass,
            "sharpe_pass": sharpe_pass,
        },
    )


# ---- 血缘重放 ----


def verify_lineage_replay(
    config: StrategyConfig,
    data: ValidationData,
    replay_dates: Sequence[date] | None = None,
) -> dict[str, Any]:
    """用回读配置重新实例化策略，逐日重算榜单并比对字节级哈希。"""
    first = _build_strategy(config, data)
    available = [day for day in first.trade_dates]
    if not available:
        return {"passed": False, "reason": "策略无可用交易日", "dates": []}
    if replay_dates is not None:
        dates = [day for day in replay_dates if day in set(available)]
    else:
        candidates = [
            available[len(available) // 4],
            available[len(available) // 2],
            available[(3 * len(available)) // 4],
        ]
        dates = list(dict.fromkeys(candidates))
    if not dates:
        return {"passed": False, "reason": "重放日不在可用区间", "dates": []}

    second = _build_strategy(StrategyConfig.from_dict(config.to_dict()), data)
    records: list[dict[str, Any]] = []
    for day in dates:
        first_signals = signals_to_dicts(first.generate_signals(day))
        second_signals = signals_to_dicts(second.generate_signals(day))
        first_hash = compute_dict_hash({"signals": first_signals})
        second_hash = compute_dict_hash({"signals": second_signals})
        records.append(
            {
                "trade_date": day,
                "n_signals": len(first_signals),
                "signal_hash": first_hash,
                "rerun_hash": second_hash,
                "passed": first_hash == second_hash,
            }
        )
    passed = all(record["passed"] for record in records)
    return {
        "passed": passed,
        "config_hash": config.config_hash,
        "config_hash_roundtrip": StrategyConfig.from_dict(config.to_dict()).config_hash,
        "dates": records,
    }


# ---- 报告 ----


@dataclass
class ConfigValidationReport:
    """单配置验证九条 + gate 结论。"""

    generated_at: str
    config: StrategyConfig
    version: StrategyVersionRef | None
    checks: dict[str, ValidationCheck]
    base: StrategyBacktestResult
    replay: dict[str, Any]
    gates: dict[str, GateEvidence] = field(default_factory=dict)
    report_path: Path | None = None
    run_id: int | None = None

    @property
    def nine_complete(self) -> bool:
        return set(self.checks) == set(VALIDATION_KEYS) and all(
            check.status != "fail" for check in self.checks.values()
        )

    def m2_checks(self) -> list[M2Check]:
        anchor = self.gates.get("anchor")
        parity = self.gates.get("parity")
        return [
            M2Check(
                key="nine_checks",
                title="验证九条结构化结论",
                passed=self.nine_complete,
                summary=f"{sum(check.status != 'fail' for check in self.checks.values())}/9 条完成",
                details={key: check.status for key, check in self.checks.items()},
            ),
            M2Check(
                key="anchor",
                title="锚点相关性 > 阈值（复跑票 19）",
                passed=anchor is not None and anchor.passed,
                summary=anchor.summary if anchor is not None else "未提供锚点复跑证据",
                details=anchor.metrics if anchor is not None else {},
            ),
            M2Check(
                key="parity",
                title="双引擎四语义一致（复跑票 20）",
                passed=parity is not None and parity.passed,
                summary=parity.summary if parity is not None else "未提供双引擎复跑证据",
                details=parity.metrics if parity is not None else {},
            ),
            M2Check(
                key="lineage",
                title="任意历史日榜单血缘重放一致（复跑票 15）",
                passed=bool(self.replay.get("passed")),
                summary=(
                    f"{len(self.replay.get('dates') or [])} 个历史日重放"
                    f"{'一致' if self.replay.get('passed') else '不一致'}"
                ),
                details=self.replay,
            ),
            M2Check(
                key="config_version",
                title="报告挂 strategy_config 版本",
                passed=self.version is not None,
                summary=(
                    f"{self.config.name} v{self.version.version}"
                    if self.version is not None
                    else "未提供版本引用"
                ),
                details={
                    "config_hash": self.config.config_hash,
                    "version": self.version.to_dict() if self.version else None,
                },
            ),
            M2Check(
                key="report_persisted",
                title="报告已落盘",
                passed=self.report_path is not None and self.report_path.exists(),
                summary=(
                    str(self.report_path) if self.report_path is not None else "报告尚未写入磁盘"
                ),
            ),
        ]

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "generated_at": self.generated_at,
                "strategy": {
                    "name": self.config.name,
                    "config_hash": self.config.config_hash,
                    "config": self.config.to_dict(),
                    "version": self.version.to_dict() if self.version else None,
                    "run_id": self.run_id,
                },
                "base": self.base.to_dict(),
                "fill_feasibility": FILL_FEASIBILITY,
                "fill_feasibility_note": FILL_FEASIBILITY_NOTE,
                "checks": {key: check.to_dict() for key, check in self.checks.items()},
                "replay": self.replay,
                "gates": {key: gate.to_dict() for key, gate in self.gates.items()},
                "m2_checks": [check.to_dict() for check in self.m2_checks()],
                "report_path": str(self.report_path) if self.report_path else None,
            }
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, allow_nan=False)

    def save(self, path: Path) -> Path:
        self.report_path = Path(path)
        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        self.report_path.touch()
        self.report_path.write_text(self.to_json(), encoding="utf-8")
        return self.report_path


@dataclass
class M2Report:
    """三配置 M2 验收报告。"""

    generated_at: str
    reports: list[ConfigValidationReport]
    checklist: list[M2Check]
    report_path: Path | None = None

    @property
    def passed(self) -> bool:
        return bool(self.checklist) and all(check.passed for check in self.checklist)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "generated_at": self.generated_at,
                "passed": self.passed,
                "checklist": [check.to_dict() for check in self.checklist],
                "configs": [report.to_dict() for report in self.reports],
                "report_path": str(self.report_path) if self.report_path else None,
            }
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, allow_nan=False)

    def save(self, path: Path) -> Path:
        self.report_path = Path(path)
        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        self.report_path.touch()
        self.report_path.write_text(self.to_json(), encoding="utf-8")
        return self.report_path


# ---- 编排 ----


def run_validation_nine(
    config: StrategyConfig,
    data: ValidationData,
    settings: ValidationSettings,
    *,
    version: StrategyVersionRef | None = None,
    anchor: GateEvidence | None = None,
    parity: GateEvidence | None = None,
    replay_dates: Sequence[date] | None = None,
) -> ConfigValidationReport:
    """对单个配置执行验证九条，返回结构化报告。"""
    base = _run(config, data, settings)
    checks: dict[str, ValidationCheck] = {}
    checks["single_factor"] = _check_single_factor(config, data, settings)
    checks["in_out_sample"] = _check_in_out_sample(config, data, settings)
    checks["walk_forward"] = _check_walk_forward(config, data, settings)
    plateau_check, plateau_runs = _check_parameter_plateau(config, data, settings, base)
    checks["parameter_plateau"] = plateau_check
    checks["cost_sensitivity"] = _check_cost_sensitivity(config, data, settings, base)
    checks["multiple_testing"] = _check_multiple_testing(config, data, settings, base, plateau_runs)
    regime_runs = _regime_runs(config, data, settings)
    checks["regime_split"] = _check_regime_split(regime_runs)
    checks["capacity"] = _check_capacity(config, data, settings, base)
    checks["stress"] = _check_stress(regime_runs, base, settings)
    replay = verify_lineage_replay(config, data, replay_dates)
    gates: dict[str, GateEvidence] = {}
    if anchor is not None:
        gates["anchor"] = anchor
    if parity is not None:
        gates["parity"] = parity
    return ConfigValidationReport(
        generated_at=datetime.now().isoformat(timespec="seconds"),
        config=config,
        version=version,
        checks=checks,
        base=base,
        replay=replay,
        gates=gates,
    )


def run_m2_validation(
    configs: Sequence[StrategyConfig],
    data: ValidationData,
    settings: ValidationSettings,
    *,
    versions: Mapping[str, StrategyVersionRef] | None = None,
    anchor: GateEvidence | None = None,
    parity: GateEvidence | None = None,
    output_dir: Path | None = None,
    conn: Connection | None = None,
    replay_dates: Sequence[date] | None = None,
) -> M2Report:
    """跑三出厂配置验证九条，生成 M2 验收报告（可落盘并挂配置版本）。"""
    version_map = dict(versions or {})
    reports: list[ConfigValidationReport] = []
    for config in configs:
        version = version_map.get(config.name)
        report = run_validation_nine(
            config,
            data,
            settings,
            version=version,
            anchor=anchor,
            parity=parity,
            replay_dates=replay_dates,
        )
        path: Path | None = None
        if output_dir is not None:
            suffix = f"v{version.version}" if version is not None else config.config_hash[:8]
            path = Path(output_dir) / f"validation_{_slug(config.name)}_{suffix}.json"
        if conn is not None and version is not None:
            report.run_id = record_backtest_run(
                conn,
                strategy_id=version.strategy_id,
                params={
                    "kind": "validation_nine",
                    "config_hash": config.config_hash,
                    "version": version.version,
                    "start": settings.start,
                    "end": settings.end,
                    "rebalance": settings.rebalance,
                },
                metrics=report.base.metrics_dict(),
                result_path=str(path) if path is not None else None,
            )
        if path is not None:
            report.save(path)
        reports.append(report)

    has_reports = bool(reports)
    all_nine = has_reports and all(report.nine_complete for report in reports)
    all_anchor = anchor is not None and anchor.passed
    all_parity = parity is not None and parity.passed
    all_lineage = has_reports and all(bool(report.replay.get("passed")) for report in reports)
    three_configs = len(reports) >= 3
    all_versions = has_reports and all(report.version is not None for report in reports)
    persisted = (
        output_dir is not None
        and has_reports
        and all(
            report.report_path is not None and report.report_path.exists() for report in reports
        )
    )

    checklist = [
        M2Check(
            key="nine_checks",
            title="验证九条结构化结论",
            passed=all_nine,
            summary=f"{sum(report.nine_complete for report in reports)}/{len(reports)} 配置通过",
            details={
                report.config.name: {key: check.status for key, check in report.checks.items()}
                for report in reports
            },
        ),
        M2Check(
            key="anchor",
            title="锚点相关性 > 0.95（复跑票 19）",
            passed=all_anchor,
            summary=anchor.summary if anchor is not None else "未提供锚点复跑证据",
            details=anchor.metrics if anchor is not None else {},
        ),
        M2Check(
            key="parity",
            title="双引擎四语义一致（复跑票 20）",
            passed=all_parity,
            summary=parity.summary if parity is not None else "未提供双引擎复跑证据",
            details=parity.metrics if parity is not None else {},
        ),
        M2Check(
            key="lineage",
            title="任意历史日重跑榜单一致（复跑票 15）",
            passed=all_lineage,
            summary=(
                f"{sum(bool(report.replay.get('passed')) for report in reports)}/"
                f"{len(reports)} 配置重放一致"
            ),
            details={report.config.name: report.replay.get("dates") for report in reports},
        ),
        M2Check(
            key="three_config_reports",
            title="三配置回测报告可生成",
            passed=three_configs,
            summary=f"已生成 {len(reports)} 份配置报告",
            details={"configs": [report.config.name for report in reports]},
        ),
        M2Check(
            key="config_version",
            title="报告挂 strategy_config 版本",
            passed=all_versions,
            summary=(
                f"{sum(report.version is not None for report in reports)}/"
                f"{len(reports)} 配置带版本引用"
            ),
            details={
                report.config.name: (
                    report.version.to_dict() if report.version is not None else None
                )
                for report in reports
            },
        ),
        M2Check(
            key="reports_persisted",
            title="报告落盘",
            passed=persisted,
            summary=(
                f"{sum(report.report_path is not None for report in reports)}/"
                f"{len(reports)} 份报告已写入"
            ),
            details={
                report.config.name: (str(report.report_path) if report.report_path else None)
                for report in reports
            },
        ),
    ]

    m2_report = M2Report(
        generated_at=datetime.now().isoformat(timespec="seconds"),
        reports=reports,
        checklist=checklist,
    )
    if output_dir is not None:
        m2_path = Path(output_dir) / f"m2_validation_{date.today():%Y%m%d}.json"
        m2_report.save(m2_path)
    return m2_report


def settings_from_config(
    config: StrategyConfig,
    *,
    start: date,
    end: date,
    **overrides: Any,
) -> ValidationSettings:
    """便捷入口：从策略配置创建验证参数。"""
    return ValidationSettings.from_config(config, start=start, end=end, **overrides)
