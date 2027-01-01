"""阈值可满足性体检：区分「激活了但永远空榜」的三种 0。

- `data_unavailable`：过滤项/因子约束当日整列无值 ⇒ 无法判定（票 52 的跳过分支），
  或约束虽有值但全市场可判定样本不足 1% ⇒ 宽度太薄，交集 0 不能归因于配置；
  不能据此说配置有问题；
- `threshold_infeasible`：约束都可判定，但**全市场**同时满足的标的数为 0
  ⇒ 阈值组合本身写死了，换任何一天的行情都出不了榜，必须在激活前拒绝；
- `market_state`：全市场有交集，只是当日候选池与之无交集（硬过滤收窄或行情状态）
  ⇒ 允许出空榜，但报告里要写清是哪一层收窄的。

纯逻辑：入参是单日截面 meta（index=symbol）与逐因子当日截面 Series，不碰网络也不碰库，
落盘数据由调用方（`quant/pipeline/feasibility.py`）准备。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from itertools import product
from math import ceil
from typing import Any

import pandas as pd

from quant.core.numeric import numeric_series
from quant.strategy.config import StrategyConfig
from quant.strategy.filters import apply_filters

VERDICT_OK = "ok"
VERDICT_INFEASIBLE = "threshold_infeasible"
VERDICT_MARKET = "market_state"
VERDICT_DATA = "data_unavailable"
VERDICT_NOT_MEASURED = "not_measured"

OP_GE = ">="
OP_LE = "<="

# 回看窗复核：至少 10% 的交易日能出榜才算「行情状态」，偶发一天出 1 只仍是配置写死
MIN_WINDOW_DAYS = 10
MIN_HIT_RATIO = 0.1
# 「全市场无交集」是关于配置的断言，前提是市场样本够宽：覆盖率不足 1% 时交集 0
# 更可能说明因子面板太薄（票 51），不能据此否决配置。
MIN_MARKET_COVERAGE = 0.01


@dataclass(frozen=True)
class ConstraintCheck:
    """单个因子阈值硬约束的当日实测。"""

    factor: str
    op: str
    threshold: float
    judgeable: bool
    market_values: int
    market_satisfy: int
    pool_values: int
    pool_satisfy: int
    market_total: int
    pool_total: int

    def label(self) -> str:
        return f"{self.factor}{self.op}{self.threshold:g}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor": self.factor,
            "op": self.op,
            "threshold": self.threshold,
            "judgeable": self.judgeable,
            "market_values": self.market_values,
            "market_satisfy": self.market_satisfy,
            "pool_values": self.pool_values,
            "pool_satisfy": self.pool_satisfy,
            "market_total": self.market_total,
            "pool_total": self.pool_total,
        }


@dataclass(frozen=True)
class FeasibilityReport:
    config_name: str
    trade_date: date | None
    verdict: str
    universe: int
    candidates: int
    final: int
    market_intersection: int | None
    constraints: tuple[ConstraintCheck, ...] = ()
    excluded: dict[str, int] = field(default_factory=dict)
    unavailable: tuple[str, ...] = ()
    pairwise: dict[str, int] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()
    missing_inputs: tuple[str, ...] = ()
    window: dict[str, Any] | None = None

    @property
    def infeasible(self) -> bool:
        return self.verdict == VERDICT_INFEASIBLE

    @property
    def measured(self) -> bool:
        return self.verdict != VERDICT_NOT_MEASURED

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_name": self.config_name,
            "trade_date": self.trade_date.isoformat() if self.trade_date else None,
            "verdict": self.verdict,
            "universe": self.universe,
            "candidates": self.candidates,
            "final": self.final,
            "market_intersection": self.market_intersection,
            "constraints": [item.to_dict() for item in self.constraints],
            "excluded": dict(self.excluded),
            "unavailable": list(self.unavailable),
            "pairwise": dict(self.pairwise),
            "reasons": list(self.reasons),
            "missing_inputs": list(self.missing_inputs),
            "window": dict(self.window) if self.window else None,
        }

    def describe(self) -> str:
        lines = [
            f"{self.config_name}｜基准日 {self.trade_date}｜"
            f"宇宙 {self.universe} → 硬过滤后候选 {self.candidates} → 阈值后 {self.final}",
            f"  判定：{self.verdict}｜全市场阈值同时满足 {self.market_intersection} 只",
        ]
        for reason in self.reasons:
            lines.append(f"  - {reason}")
        if self.excluded:
            lines.append(f"  硬过滤淘汰：{self.excluded}")
        for item in self.constraints:
            lines.append(
                f"  约束 {item.label()}：全市场有值 {item.market_values}/{item.market_total} "
                f"满足 {item.market_satisfy}；候选内有值 {item.pool_values}/{item.pool_total} "
                f"满足 {item.pool_satisfy}"
                + ("" if item.judgeable else "（当日整列无值 ⇒ 跳过，不可判定）")
            )
        if self.pairwise:
            lines.append(f"  两两交集：{self.pairwise}")
        if self.unavailable:
            lines.append(f"  因整列无值被跳过：{list(self.unavailable)}")
        if self.missing_inputs:
            lines.append(f"  当日没有该因子截面：{list(self.missing_inputs)}")
        if self.window:
            lines.append(
                f"  回看窗复核：可测 {self.window['days_checked']} 天，"
                f"其中 {self.window['days_with_candidates']} 天能出榜、"
                f"{self.window['days_market_feasible']} 天全市场可满足"
                f"（最好 {self.window['max_final']} 只 @{self.window['best_date']}）"
            )
        return "\n".join(lines)


class ThresholdInfeasible(Exception):
    """阈值组合不可满足 ⇒ 拒绝安装/激活，明细随异常带出。"""

    def __init__(self, message: str, reports: Sequence[FeasibilityReport]) -> None:
        super().__init__(message)
        self.reports = list(reports)

    def to_dict(self) -> list[dict[str, Any]]:
        return [report.to_dict() for report in self.reports]


FeasibilityGate = Callable[[StrategyConfig, date | None], FeasibilityReport]


@dataclass(frozen=True)
class WindowStats:
    """回看窗内逐日实测「硬过滤 + 阈值」的结果，用来区分配置写死 vs 当日行情。"""

    days_checked: int
    days_with_candidates: int
    max_final: int
    best_date: date | None
    days_market_feasible: int = 0

    @property
    def hit_ratio(self) -> float:
        return self.days_with_candidates / self.days_checked if self.days_checked else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "days_checked": self.days_checked,
            "days_with_candidates": self.days_with_candidates,
            "max_final": self.max_final,
            "best_date": self.best_date.isoformat() if self.best_date else None,
            "days_market_feasible": self.days_market_feasible,
            "hit_ratio": round(self.hit_ratio, 4),
        }


def measure_window(
    config: StrategyConfig,
    meta: pd.DataFrame,
    frames: Mapping[str, pd.DataFrame | None],
    dates: Sequence[date],
) -> WindowStats:
    """窗内逐日跑同一个纯逻辑体检；只在配置被判「不可满足」时用来复核。"""
    names = dict.fromkeys(spec[0] for spec in constraint_specs(config))
    checked = with_list = market_feasible = max_final = 0
    best: date | None = None
    available = set(meta.index.get_level_values("trade_date")) if not meta.empty else set()
    for td in dates:
        if td not in available:
            continue
        factor_day = {
            name: frame.loc[td] if frame is not None and td in frame.index else None
            for name, frame in ((name, frames.get(name)) for name in names)
        }
        report = assess_threshold_feasibility(
            config,
            meta.xs(td, level="trade_date"),
            factor_day,
            trade_date=td,
        )
        checked += 1
        # 阈值全部无值的那天等于没做过滤，final=候选池大小，不能算「能出榜」
        applied = bool(report.constraints) and all(item.judgeable for item in report.constraints)
        if report.final > 0 and applied:
            with_list += 1
            if report.final > max_final:
                max_final, best = report.final, td
        # 样本太薄时的「有交集」只是几只标的的巧合，不足以支撑全市场可满足
        if report.market_intersection and applied and not thin_constraints(report):
            market_feasible += 1
    return WindowStats(checked, with_list, max_final, best, market_feasible)


def refine_with_window(
    report: FeasibilityReport,
    stats: WindowStats,
    *,
    min_days: int = MIN_WINDOW_DAYS,
    min_hit_ratio: float = MIN_HIT_RATIO,
) -> FeasibilityReport:
    """窗内**常态**能出榜 ⇒ 当日 0 是行情状态；窗内几乎天天空 ⇒ 配置写死。

    门槛定在「至少 2 天且 ≥min_hit_ratio 的天数能出榜」：一天里偶然凑出 1 只的
    配置做不了每日榜单，不能因为「窗内出现过一次」就放行（机构抱团实测 60 天 1 天）。
    """
    if report.verdict != VERDICT_INFEASIBLE:
        return replace(report, window=stats.to_dict())
    if stats.days_checked < min_days:
        return replace(
            report,
            verdict=VERDICT_DATA,
            reasons=(
                f"回看窗只有 {stats.days_checked} 天可测（<{min_days}），"
                "不足以区分配置写死与行情状态 ⇒ 判为不可判定，不能算体检通过",
            ),
            window=stats.to_dict(),
        )
    required = max(2, ceil(stats.days_checked * min_hit_ratio))
    if stats.days_with_candidates >= required:
        return replace(
            report,
            verdict=VERDICT_MARKET,
            reasons=(
                f"当日阈值组合全市场无交集，但回看窗 {stats.days_checked} 个交易日里"
                f" {stats.days_with_candidates} 天能出榜（≥{required} 天，最好 {stats.max_final} 只"
                f"@{stats.best_date}）⇒ 形态未出现/行情状态，不是配置写死",
            ),
            window=stats.to_dict(),
        )
    return replace(
        report,
        reasons=(
            *report.reasons,
            f"回看窗 {stats.days_checked} 个交易日里只有 {stats.days_with_candidates} 天能出榜"
            f"（<{required} 天，全市场可满足 {stats.days_market_feasible} 天）"
            " ⇒ 与具体某天行情无关，作为每日榜单等于常空",
        ),
        window=stats.to_dict(),
    )


def require_feasible(
    reports: Sequence[FeasibilityReport],
    *,
    action: str,
) -> list[FeasibilityReport]:
    """不可满足 ⇒ 抛 ThresholdInfeasible；不可判定/未测量只留痕，不冒充通过。"""
    blocked = [report for report in reports if report.infeasible]
    if blocked:
        names = "、".join(report.config_name for report in blocked)
        raise ThresholdInfeasible(
            f"{action} 被拒绝：{names} 的因子阈值组合在全市场无交集，激活后永远空榜。"
            + "\n"
            + "\n".join(report.describe() for report in blocked),
            blocked,
        )
    return list(reports)


def constraint_specs(config: StrategyConfig) -> list[tuple[str, str, float]]:
    """因子阈值硬约束的执行顺序：先 min 后 max，同名两条都算。"""
    filters = config.filters
    return [
        *[(name, OP_GE, float(value)) for name, value in filters.factor_min.items()],
        *[(name, OP_LE, float(value)) for name, value in filters.factor_max.items()],
    ]


def coverage_floor(market_total: int) -> int:
    """判定「全市场无交集」所需的最小可判定样本数。"""
    return max(1, ceil(int(market_total) * MIN_MARKET_COVERAGE))


def thin_constraints(report: FeasibilityReport) -> list[ConstraintCheck]:
    """可判定但全市场样本太薄的约束——它们的交集 0 说明的是面板宽度，不是配置。"""
    floor = coverage_floor(report.universe)
    return [item for item in report.constraints if item.judgeable and item.market_values < floor]


def _satisfy(series: pd.Series, op: str, threshold: float) -> pd.Series:
    if op == OP_GE:
        return series.notna() & (series >= threshold)
    return series.notna() & (series <= threshold)


def _intersect(masks: Sequence[pd.Series]) -> pd.Series:
    out = masks[0].copy()
    for mask in masks[1:]:
        out = out & mask
    return out


def _pairwise(labels: Sequence[str], masks: Mapping[str, pd.Series]) -> dict[str, int]:
    out: dict[str, int] = {}
    for index, left in enumerate(labels):
        for right in labels[index + 1 :]:
            out[f"{left}∩{right}"] = int((masks[left] & masks[right]).sum())
    return out


def _histogram(excluded: Mapping[str, str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for reason in excluded.values():
        counts[reason] = counts.get(reason, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: -item[1]))


DEFAULT_QUANTILES = (0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95)


def sweep_threshold_feasibility(
    config: StrategyConfig,
    meta_day: pd.DataFrame,
    factor_day: Mapping[str, pd.Series | None],
    *,
    quantiles: Sequence[float] = DEFAULT_QUANTILES,
    top: int = 25,
) -> list[dict[str, Any]]:
    """把阈值摊成「可达区间地图」：逐约束取自身分布分位数（含现值），组合实测算交集。

    只用于给不可满足的配置挑一个可达阈值，不做自动调参——改哪一档由人决定并留版本痕迹。
    """
    hard = apply_filters(meta_day, config.filters)
    pool = pd.Index(hard.eligible)
    per_constraint: list[list[tuple[str, pd.Series, pd.Series]]] = []

    for name, op, current in constraint_specs(config):
        raw = factor_day.get(name)
        if raw is None:
            continue
        series = numeric_series(raw).reindex(meta_day.index)
        observed = series.dropna()
        levels = {round(float(current), 6)}
        levels.update(
            round(float(observed.quantile(q)), 6) for q in quantiles if not observed.empty
        )
        options = []
        for threshold in sorted(levels):
            options.append(
                (
                    f"{name}{op}{threshold:g}",
                    _satisfy(series, op, threshold),
                    _satisfy(series.reindex(pool), op, threshold),
                )
            )
        per_constraint.append(options)

    if not per_constraint:
        return []

    rows: list[dict[str, Any]] = []
    for combo in product(*per_constraint):
        market = int(_intersect([item[1] for item in combo]).sum())
        passed = int(_intersect([item[2] for item in combo]).sum())
        rows.append(
            {"constraints": " & ".join(item[0] for item in combo), "market": market, "pool": passed}
        )
    rows.sort(key=lambda row: (-row["pool"], -row["market"], row["constraints"]))
    return rows[: max(1, int(top))]


def assess_threshold_feasibility(
    config: StrategyConfig,
    meta_day: pd.DataFrame,
    factor_day: Mapping[str, pd.Series | None],
    *,
    trade_date: date | None = None,
) -> FeasibilityReport:
    """实测算一遍「硬过滤 + 因子阈值」还剩几只，并给逐项淘汰直方图。

    `factor_day` 的值是**原始因子值**的当日截面（与引擎硬约束口径一致，不做预处理）；
    给 None 表示当日没有该因子的截面。
    """
    specs = constraint_specs(config)

    if meta_day.empty:
        return FeasibilityReport(
            config_name=config.name,
            trade_date=trade_date,
            verdict=VERDICT_NOT_MEASURED,
            universe=0,
            candidates=0,
            final=0,
            market_intersection=None,
            reasons=("当日没有截面数据，无法做可满足性判定（未测量 ≠ 通过）",),
            missing_inputs=tuple(name for name, _, _ in specs),
        )

    index = meta_day.index
    hard = apply_filters(meta_day, config.filters)
    pool = pd.Index(hard.eligible)

    checks: list[ConstraintCheck] = []
    market_masks: dict[str, pd.Series] = {}
    pool_masks: dict[str, pd.Series] = {}
    unjudgeable: list[str] = []
    missing: list[str] = []

    for name, op, threshold in specs:
        raw = factor_day.get(name)
        series = None if raw is None else numeric_series(raw).reindex(index)
        label = f"{name}{op}{threshold:g}"
        if series is None or not bool(series.notna().any()):
            if series is None:
                missing.append(name)
            unjudgeable.append(f"factor:{name}")
            checks.append(
                ConstraintCheck(
                    factor=name,
                    op=op,
                    threshold=threshold,
                    judgeable=False,
                    market_values=0 if series is None else int(series.notna().sum()),
                    market_satisfy=0,
                    pool_values=0,
                    pool_satisfy=0,
                    market_total=len(index),
                    pool_total=len(pool),
                )
            )
            continue
        market_mask = _satisfy(series, op, threshold)
        pool_series = series.reindex(pool)
        pool_mask = _satisfy(pool_series, op, threshold)
        market_masks[label] = market_mask
        pool_masks[label] = pool_mask
        checks.append(
            ConstraintCheck(
                factor=name,
                op=op,
                threshold=threshold,
                judgeable=True,
                market_values=int(series.notna().sum()),
                market_satisfy=int(market_mask.sum()),
                pool_values=int(pool_series.notna().sum()),
                pool_satisfy=int(pool_mask.sum()),
                market_total=len(index),
                pool_total=len(pool),
            )
        )

    labels = list(market_masks)
    floor = coverage_floor(len(index))
    thin = [item for item in checks if item.judgeable and item.market_values < floor]
    market_intersection = (
        int(_intersect([market_masks[label] for label in labels]).sum())
        if labels
        # 没有阈值约束时，全市场口径就是候选池本身
        else len(index)
    )
    final = int(_intersect([pool_masks[label] for label in labels]).sum()) if labels else len(pool)

    unavailable = [*hard.unavailable, *dict.fromkeys(unjudgeable)]
    reasons: list[str] = []
    pairwise = (
        _pairwise(labels, market_masks) if market_intersection == 0 and len(labels) > 1 else {}
    )

    if specs and not labels:
        verdict = VERDICT_DATA
        reasons.append(
            f"全部 {len(specs)} 个因子阈值当日都没有可判定值"
            f"（无截面 {list(dict.fromkeys(missing))}）⇒ 阈值形同不存在，"
            f"榜单宽度等于候选池 {len(pool)} 只，不能据此说配置体检通过，先修数据"
        )
    elif final > 0:
        verdict = VERDICT_OK
        if unavailable:
            reasons.append(
                f"{final} 只通过，但 {unavailable} 当日整列无值被跳过 ⇒ 榜单宽于配置，不可直接采信"
            )
    elif market_intersection == 0 and thin:
        verdict = VERDICT_DATA
        detail = "、".join(f"{item.label()} 全市场可判定 {item.market_values}" for item in thin)
        reasons.append(
            f"阈值组合当日交集 0，但 {detail}/{len(index)} 低于判定所需的 "
            f"{floor} 只（覆盖率 <{MIN_MARKET_COVERAGE:.0%}）"
            " ⇒ 只能说因子面板太薄（票 51），不能据此否决配置"
        )
    elif market_intersection == 0:
        verdict = VERDICT_INFEASIBLE
        detail = "、".join(
            f"{item.label()} 全市场满足 {item.market_satisfy}" for item in checks if item.judgeable
        )
        reasons.append(
            f"阈值组合在全市场无交集（{detail}；交集 0）"
            " ⇒ 该配置在任何一天都出不了榜，须把阈值改到可达区间后另存新版本"
        )
    elif hard.unavailable:
        verdict = VERDICT_DATA
        reasons.append(f"硬过滤输入整列无值而被跳过：{list(hard.unavailable)}")
    elif not hard.eligible:
        verdict = VERDICT_MARKET
        reasons.append("硬过滤之后候选已为 0（逐项淘汰见 excluded），与因子阈值无关")
    else:
        verdict = VERDICT_MARKET
        reasons.append(
            f"全市场有 {market_intersection} 只同时满足阈值，但与当日 {len(pool)} 只候选无交集"
            " ⇒ 硬过滤收窄 + 行情状态，属市场状态而非配置写死"
        )

    return FeasibilityReport(
        config_name=config.name,
        trade_date=trade_date,
        verdict=verdict,
        universe=len(index),
        candidates=len(pool),
        final=final,
        market_intersection=market_intersection,
        constraints=tuple(checks),
        excluded=_histogram(hard.excluded),
        unavailable=tuple(unavailable),
        pairwise=pairwise,
        reasons=tuple(reasons),
        missing_inputs=tuple(dict.fromkeys(missing)),
    )
