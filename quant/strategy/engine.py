"""配置化策略引擎：JSON 配置 → 截面打分 → TopN 信号（不发单）。

规格：详细设计 §7.1。
- score = Σ w_i · norm(factor_i)，NaN 视作截面中位（贡献 0）
- 加权方式：fixed（配置权重）/ equal（因子等权）/ ic_weighted（w ∝ |RankIC|）
- 组合约束：top_n、max_weight、turnover_cap
- 输出含分数、因子贡献与入选原因标签；同配置同日重跑结果一致
- 引擎只产信号，不产生订单
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import cast

import numpy as np
import pandas as pd

from quant.core.logger import logger
from quant.factor.engine import FactorData
from quant.factor.preprocess import apply_preprocess
from quant.portfolio.optimizer import (
    OptimizerError,
    PortfolioConstraints,
    solve_portfolio,
)
from quant.strategy.config import StrategyConfig
from quant.strategy.filters import FilterResult, apply_filters

IC_MIN_OBSERVATIONS = 3
REASON_TOP_N = 2
WEIGHT_EPS = 1e-12


@dataclass(frozen=True)
class Signal:
    """单只股票的选股信号（不发单）。"""

    trade_date: date
    symbol: str
    rank: int
    score: float
    weight: float
    factor_contributions: dict[str, float]
    reason_codes: list[str]

    def to_dict(self) -> dict:
        return {
            "trade_date": self.trade_date.isoformat(),
            "symbol": self.symbol,
            "rank": self.rank,
            "score": self.score,
            "weight": self.weight,
            "factor_contributions": dict(self.factor_contributions),
            "reason_codes": list(self.reason_codes),
        }


class ConfigurableStrategy:
    """JSON 配置驱动的截面选股策略。"""

    def __init__(
        self,
        config: StrategyConfig,
        factor_panels: Mapping[str, pd.DataFrame],
        meta: pd.DataFrame,
        forward_returns: pd.DataFrame | None = None,
        factor_versions: Mapping[str, int] | None = None,
        return_panel: pd.DataFrame | None = None,
    ) -> None:
        self.config = config
        self.factor_versions = dict(factor_versions or {})

        constraint_names = list(self.config.filters.factor_min) + list(
            self.config.filters.factor_max
        )
        required = list(dict.fromkeys([*config.factor_names, *constraint_names]))
        missing = [name for name in required if name not in factor_panels]
        if missing:
            raise ValueError(f"缺少因子数据 {missing}；需提供 {required} 全部 panel")

        self._panels = {name: _normalize_panel(factor_panels[name]) for name in required}
        self._meta = _normalize_meta(meta)
        self._forward_returns = (
            _normalize_panel(forward_returns) if forward_returns is not None else None
        )
        self._return_panel = _normalize_panel(return_panel) if return_panel is not None else None
        self._factor_data = _build_factor_data(self._meta)
        self._processed = {
            fw.name: apply_preprocess(self._panels[fw.name], fw.pre, self._factor_data)
            for fw in config.factors
        }
        self._meta_dates = set(self._meta.index.get_level_values("trade_date"))
        self._ic_weight_cache: dict[date, dict[str, float]] = {}
        self._last_filter: FilterResult | None = None

    # ---- 对外接口 ----

    @property
    def last_filter(self) -> FilterResult | None:
        """最近一次 generate_signals 的过滤结果，供管线上报不可判定的硬过滤。"""
        return self._last_filter

    @property
    def trade_dates(self) -> list[date]:
        return sorted(self._meta_dates)

    def set_return_panel(self, returns: pd.DataFrame | None) -> None:
        """注入个股日收益（回测由行情推导），供均值方差/风险平价使用。"""
        self._return_panel = _normalize_panel(returns) if returns is not None else None

    def missing_factor_flags(self, start: date, end: date) -> list[str]:
        """区间内整段无值的因子：报告留痕，不参与信号。"""
        flags: list[str] = []
        begin, finish = start, end
        for name, panel in self._panels.items():
            days = pd.DatetimeIndex(panel.index).to_series().dt.date.to_numpy()
            mask = (days >= begin) & (days <= finish)
            window = panel.loc[mask]
            if window.empty or not bool(window.notna().to_numpy().any()):
                flags.append(name)
        return sorted(flags)

    def degraded_factor_flags(self) -> dict[str, str]:
        """配置引用的因子中带 degraded 标记的：{因子名: 降级原因}。"""
        from quant.factor.bootstrap import discover_factor_specs

        specs = {spec.name: spec for spec in discover_factor_specs()}
        flags: dict[str, str] = {}
        for name in self.config.factor_names:
            spec = specs.get(name)
            if spec is None or not spec.metadata.get("degraded"):
                continue
            flags[name] = str(spec.metadata.get("degraded_reason") or "degraded")
        return flags

    def resolve_factor_weights(self, trade_date: date | pd.Timestamp | str) -> dict[str, float]:
        """解析当日生效的因子权重。

        ic_weighted 使用截至 T-1 的 RankIC 窗口；数据不足时回退配置权重。
        """
        td = _as_date(trade_date)
        if td in self._ic_weight_cache:
            return dict(self._ic_weight_cache[td])

        mode = self.config.selection.weighting
        configured = {fw.name: fw.weight for fw in self.config.factors}

        if mode in {"fixed", "bandit"}:
            resolved = configured
        elif mode == "equal":
            equal_weight = 1.0 / len(configured)
            resolved = {name: equal_weight for name in configured}
        else:
            resolved = self._ic_weights(td, configured)

        self._ic_weight_cache[td] = dict(resolved)
        return dict(resolved)

    def generate_signals(
        self,
        trade_date: date | pd.Timestamp | str,
        previous_weights: Mapping[str, float] | None = None,
    ) -> list[Signal]:
        """生成单日 TopN 信号（按排名排序）。"""
        td = _as_date(trade_date)
        if td not in self._meta_dates:
            raise ValueError(f"{td} 不在可用 meta 日期内（{self._date_span()}）")

        filter_result = self.filter_universe(td)
        self._last_filter = filter_result
        if not filter_result.eligible:
            return []

        weights = self.resolve_factor_weights(td)
        contributions = self._contribution_frame(td, filter_result.eligible, weights)

        covered = cast(pd.Series, contributions.notna().any(axis=1))
        if not covered.any():
            return []
        scores = contributions.fillna(0.0).sum(axis=1)[covered]

        ranked = scores.sort_index().sort_values(ascending=False, kind="mergesort")
        selected = list(ranked.index[: self.config.selection.top_n])

        weights_out = self._portfolio_weights(
            td, selected, scores, filter_result.eligible, previous_weights
        )
        selected = [symbol for symbol in selected if weights_out.get(symbol, 0.0) > WEIGHT_EPS]

        signals: list[Signal] = []
        for rank, symbol in enumerate(selected, start=1):
            row = contributions.loc[symbol].fillna(0.0)
            reason_codes = [
                name
                for name, value in row.sort_values(ascending=False).items()
                if value > 0 and weights.get(name, 0.0) > 0
            ][:REASON_TOP_N]
            signals.append(
                Signal(
                    trade_date=td,
                    symbol=symbol,
                    rank=rank,
                    score=float(scores[symbol]),
                    weight=float(weights_out.get(symbol, 0.0)),
                    factor_contributions={
                        name: float(row[name]) for name in self.config.factor_names
                    },
                    reason_codes=reason_codes,
                )
            )
        return signals

    def generate_history(
        self,
        start: date | pd.Timestamp | str,
        end: date | pd.Timestamp | str,
    ) -> dict[date, list[Signal]]:
        """按交易日区间生成历史榜单（换手约束使用前一日权重）。"""
        start_date, end_date = _as_date(start), _as_date(end)
        result: dict[date, list[Signal]] = {}
        previous: dict[str, float] = {}
        for td in self.trade_dates:
            if td < start_date or td > end_date:
                continue
            signals = self.generate_signals(td, previous_weights=previous)
            previous = {signal.symbol: signal.weight for signal in signals}
            result[td] = signals
        return result

    def filter_universe(self, trade_date: date | pd.Timestamp | str) -> FilterResult:
        """按配置过滤当日股票池，再执行因子阈值硬约束（原始因子值）。

        硬约束按「当日候选池整列无值 ⇒ 不可判定」跳过并上报，
        个别标的缺值仍按排除处理——「不知道」不能执行成「都不合格」。
        """
        td = _as_date(trade_date)
        meta_row = self._meta.xs(td, level="trade_date")
        result = apply_filters(meta_row, self.config.filters)
        filters = self.config.filters
        constraint_names = list(dict.fromkeys([*filters.factor_min, *filters.factor_max]))
        if not constraint_names:
            return result

        # 每个约束只取一次当日截面，用于区分「整列无值」与「单标的缺值」
        columns = {
            name: self._constraint_values(name, td, result.eligible) for name in constraint_names
        }
        unjudgeable = [f"factor:{name}" for name, values in columns.items() if values is None]

        excluded = dict(result.excluded)
        eligible: list[str] = []
        for symbol in result.eligible:
            reason = self._factor_constraint_failure(symbol, columns)
            if reason is not None:
                excluded[symbol] = reason
            else:
                eligible.append(symbol)
        return FilterResult(
            eligible=eligible,
            excluded=excluded,
            unavailable=[*result.unavailable, *unjudgeable],
        )

    def _constraint_values(
        self,
        name: str,
        td: date,
        symbols: Sequence[str],
    ) -> pd.Series | None:
        """该因子在 td 针对候选池的原始截面；整列无值时返回 None（不可判定）。"""
        panel = self._panels.get(name)
        if panel is None or td not in panel.index:
            return None
        row = cast(pd.Series, panel.loc[td].reindex(pd.Index(symbols)))
        row = cast(pd.Series, pd.to_numeric(row, errors="coerce"))
        if not bool(row.notna().any()):
            return None
        return row

    def _factor_constraint_failure(
        self,
        symbol: str,
        columns: Mapping[str, pd.Series | None],
    ) -> str | None:
        filters = self.config.filters
        for name, minimum in filters.factor_min.items():
            values = columns[name]
            if values is None:
                continue
            value = values.get(symbol)
            if value is None or pd.isna(value) or float(value) < minimum:
                return f"factor:{name}"
        for name, maximum in filters.factor_max.items():
            values = columns[name]
            if values is None:
                continue
            value = values.get(symbol)
            if value is None or pd.isna(value) or float(value) > maximum:
                return f"factor:{name}"
        return None

    # ---- 内部实现 ----

    def _contribution_frame(
        self,
        td: date,
        eligible: Sequence[str],
        weights: Mapping[str, float],
    ) -> pd.DataFrame:
        data: dict[str, pd.Series] = {}
        for name in self.config.factor_names:
            weight = weights.get(name, 0.0)
            panel = self._processed[name]
            if weight == 0 or td not in panel.index:
                data[name] = pd.Series(np.nan, index=pd.Index(eligible))
                continue
            values = cast(pd.Series, panel.loc[td].reindex(eligible))
            values = cast(pd.Series, pd.to_numeric(values, errors="coerce"))
            data[name] = values * weight
        return pd.DataFrame(data, index=pd.Index(eligible))

    def _portfolio_weights(
        self,
        td: date,
        selected: Sequence[str],
        scores: pd.Series,
        eligible: Sequence[str],
        previous_weights: Mapping[str, float] | None,
    ) -> dict[str, float]:
        if not selected:
            return {}
        constraints = self._portfolio_constraints()
        industries = self._industry_map(td, set(selected) | set(eligible))
        benchmark = self._benchmark_industry_weights(eligible, industries)
        previous = {str(key): float(value) for key, value in (previous_weights or {}).items()}
        try:
            solution = solve_portfolio(
                self.config.portfolio.optimizer,
                list(selected),
                scores={
                    symbol: float(scores[symbol]) if symbol in scores else 0.0
                    for symbol in selected
                },
                returns=self._returns_before(td),
                industries=industries,
                benchmark_industry_weights=benchmark,
                previous_weights=previous,
                constraints=constraints,
            )
        except OptimizerError as exc:
            logger.warning("组合优化失败，回退等权：{}", exc)
            solution = solve_portfolio(
                "ic_weight",
                list(selected),
                previous_weights=previous,
                constraints=constraints,
            )
        if solution.fallback:
            logger.warning(
                "组合优化 {} 回退：{}", self.config.portfolio.optimizer, solution.fallback
            )
        return solution.weights

    def _portfolio_constraints(self) -> PortfolioConstraints:
        selection = self.config.selection
        portfolio = self.config.portfolio
        return PortfolioConstraints(
            max_weight=(
                portfolio.max_weight if portfolio.max_weight is not None else selection.max_weight
            ),
            turnover_cap=(
                portfolio.turnover_cap
                if portfolio.turnover_cap is not None
                else selection.turnover_cap
            ),
            industry_max_weight=portfolio.industry_max_weight,
            industry_max_deviation=portfolio.industry_max_deviation,
            risk_aversion=portfolio.risk_aversion,
            covariance_lookback_days=portfolio.covariance_lookback_days,
        )

    def _industry_map(self, td: date, symbols: set[str]) -> dict[str, str]:
        if not symbols:
            return {}
        row = self._meta.xs(td, level="trade_date")
        if "industry" not in row.columns:
            return {}
        values = row["industry"]
        result: dict[str, str] = {}
        for symbol in symbols:
            value = values.get(symbol) if hasattr(values, "get") else None
            if value is None or (isinstance(value, float) and np.isnan(value)):
                continue
            result[str(symbol)] = str(value)
        return result

    @staticmethod
    def _benchmark_industry_weights(
        eligible: Sequence[str], industries: Mapping[str, str]
    ) -> dict[str, float]:
        if not eligible or not industries:
            return {}
        total = 0
        counts: dict[str, int] = {}
        for symbol in eligible:
            industry = industries.get(str(symbol))
            if industry is None:
                continue
            counts[industry] = counts.get(industry, 0) + 1
            total += 1
        if total == 0:
            return {}
        return {industry: count / total for industry, count in counts.items()}

    def _returns_before(self, td: date) -> pd.DataFrame | None:
        if self._return_panel is None:
            return None
        frame = self._return_panel
        return frame.loc[frame.index < td]

    def _ic_weights(
        self,
        td: date,
        configured: dict[str, float],
    ) -> dict[str, float]:
        if self._forward_returns is None:
            return configured

        lookback = self.config.selection.ic_lookback_days
        scores: dict[str, float] = {}
        for name in self.config.factor_names:
            panel = self._processed[name]
            past_dates = [d for d in panel.index if d < td][-lookback:]
            ics = []
            for dt in past_dates:
                if dt not in self._forward_returns.index:
                    continue
                joined = pd.concat(
                    [panel.loc[dt], self._forward_returns.loc[dt]],
                    axis=1,
                    join="inner",
                ).dropna()
                if len(joined) < IC_MIN_OBSERVATIONS:
                    continue
                if joined.iloc[:, 0].nunique() < 2 or joined.iloc[:, 1].nunique() < 2:
                    continue
                ic = joined.iloc[:, 0].corr(joined.iloc[:, 1], method="spearman")
                if pd.notna(ic):
                    ics.append(float(ic))
            if ics:
                scores[name] = abs(float(np.mean(ics)))

        total = sum(scores.values())
        if total <= 0:
            return configured
        return {name: scores.get(name, 0.0) / total for name in self.config.factor_names}

    def _date_span(self) -> str:
        if not self._meta_dates:
            return "无可用日期"
        return f"{min(self._meta_dates)} ~ {max(self._meta_dates)}"


def signals_to_dicts(signals: Iterable[Signal]) -> list[dict]:
    return [signal.to_dict() for signal in signals]


def _as_date(value: date | pd.Timestamp | str) -> date:
    if isinstance(value, date) and not isinstance(value, pd.Timestamp):
        return value
    return cast(date, pd.Timestamp(value).date())


def _to_date_index(values) -> pd.Index:
    return pd.Index([_as_date(v) for v in values], name="trade_date")


def _normalize_panel(df: pd.DataFrame) -> pd.DataFrame:
    result = df.copy()
    result.index = _to_date_index(result.index)
    result.columns = pd.Index([str(col) for col in result.columns], name="symbol")
    result = result[~result.index.duplicated(keep="last")].sort_index()
    result = result.sort_index(axis=1)
    return cast(pd.DataFrame, result.apply(pd.to_numeric, errors="coerce"))


def _normalize_meta(meta: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(meta.index, pd.MultiIndex):
        raise ValueError("meta 需要 MultiIndex(trade_date, symbol)")
    result = meta.copy()
    dates = _to_date_index(result.index.get_level_values(0))
    symbols = pd.Index(result.index.get_level_values(1).astype(str), name="symbol")
    result.index = pd.MultiIndex.from_arrays([dates, symbols], names=["trade_date", "symbol"])
    if result.index.has_duplicates:
        raise ValueError("meta 存在重复的 (trade_date, symbol)")
    return result.sort_index()


def _build_factor_data(meta: pd.DataFrame) -> FactorData:
    def pivot(column: str, numeric: bool) -> pd.DataFrame:
        if column not in meta.columns:
            return pd.DataFrame()
        frame = cast(pd.DataFrame, meta[column].unstack("symbol"))
        if numeric:
            frame = cast(pd.DataFrame, frame.apply(pd.to_numeric, errors="coerce"))
        return frame

    return FactorData(
        circ_mv=pivot("circ_mv", numeric=True),
        industry=pivot("industry", numeric=False),
        roe=pivot("roe", numeric=True),
    )
