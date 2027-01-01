"""300 锚点回测：回测可信性 gate（详细设计 §8.3）。

规则：
- 每月首个交易日收盘发出再平衡信号（使用 snap_date <= 信号日的最新成分快照，防前视）；
- 次日开盘成交，权重按 `AnchorConfig.weighting`：equal=等权｜snapshot=成分权重（票 55 同口径对照）；
- 全程零费用；
- 回测净值与 000300 价格指数日收益相关性必须 > 0.95。

不达标时输出数据 / 复权 / 撮合分项诊断，并给出主嫌疑，禁止带病进入 M3。

口径：bars 必须是后复权价格（hfq），open/close 与 pre_close 同口径；
锚点为纯验证模拟，使用分数股、无费用、无参与率上限，不模拟整手约束。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, cast

import numpy as np
import pandas as pd

_LIMIT_MAIN = 0.10
_LIMIT_GROWTH = 0.20
_LIMIT_BJ = 0.30
_SUSPECT_THRESHOLD = 0.20


def _limit_ratio(symbol: str) -> float:
    if symbol.endswith(".BJ"):
        return _LIMIT_BJ
    if symbol.split(".")[0].startswith(("30", "68")):
        return _LIMIT_GROWTH
    return _LIMIT_MAIN


def _hard_return_bound(symbol: str) -> float:
    """单日收益硬边界：明显超过涨跌停即视为复权/脏数据嫌疑。"""
    return _limit_ratio(symbol) * 1.5 + 0.05


def _to_ts(value: date | str | pd.Timestamp) -> pd.Timestamp:
    return cast(pd.Timestamp, cast(Any, pd.Timestamp(value)).normalize())


def _clamp01(value: float) -> float:
    return float(min(1.0, max(0.0, value)))


def _pearson(left: pd.Series, right: pd.Series) -> float:
    common = left.index.intersection(right.index)
    if len(common) < 2:
        return 0.0
    x = left.loc[common]
    y = right.loc[common]
    if x.nunique() < 2 or y.nunique() < 2:
        return 0.0
    value = x.corr(y)
    return float(value) if pd.notna(value) else 0.0


def _lookup(table: pd.DataFrame, ts: pd.Timestamp, symbol: str) -> float | None:
    if symbol not in table.columns or ts not in table.index:
        return None
    value = table.at[ts, symbol]
    if pd.isna(value):
        return None
    return float(value)


def _flag(table: pd.DataFrame, ts: pd.Timestamp, symbol: str) -> bool:
    if symbol not in table.columns or ts not in table.index:
        return False
    value = table.at[ts, symbol]
    return bool(value) if pd.notna(value) else False


# ---- 配置与结果 ----


@dataclass(frozen=True)
class AnchorConfig:
    start: date
    end: date
    initial_cash: float = 1_000_000.0
    benchmark: str = "000300.SH"
    correlation_threshold: float = 0.95
    expected_size: int | None = 300
    max_snapshot_age_days: int = 45
    weighting: str = "equal"  # equal=等权组合｜snapshot=按成分权重（票 55 同口径对照组）
    min_weight_coverage: float = 0.90  # snapshot 加权时当日可交易成分里须有权重的比例下限

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError(f"锚点回测开始日 {self.start} 晚于结束日 {self.end}")
        if self.initial_cash <= 0:
            raise ValueError("initial_cash 必须为正")
        if not 0.0 < self.correlation_threshold <= 1.0:
            raise ValueError("correlation_threshold 必须在 (0, 1] 内")
        if self.weighting not in ("equal", "snapshot"):
            raise ValueError(f"weighting 只支持 equal/snapshot，收到 {self.weighting!r}")
        if not 0.0 < self.min_weight_coverage <= 1.0:
            raise ValueError("min_weight_coverage 必须在 (0, 1] 内")


@dataclass
class AnchorTrade:
    signal_date: date
    fill_date: date
    symbol: str
    side: str
    quantity: float
    price: float
    notional: float
    target_weight: float
    fee: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_date": self.signal_date.isoformat(),
            "fill_date": self.fill_date.isoformat(),
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "price": self.price,
            "notional": self.notional,
            "target_weight": self.target_weight,
            "fee": self.fee,
        }


@dataclass
class RebalanceRecord:
    signal_date: date
    fill_date: date | None
    n_members: int
    n_targets: int
    n_traded: int
    n_blocked: int
    n_missing: int
    turnover: float
    weight_error: float
    note: str = ""
    n_unweighted: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_date": self.signal_date.isoformat(),
            "fill_date": self.fill_date.isoformat() if self.fill_date else None,
            "n_members": self.n_members,
            "n_targets": self.n_targets,
            "n_traded": self.n_traded,
            "n_blocked": self.n_blocked,
            "n_missing": self.n_missing,
            "turnover": self.turnover,
            "weight_error": self.weight_error,
            "note": self.note,
            "n_unweighted": self.n_unweighted,
        }


@dataclass
class ComponentDiagnostics:
    name: str
    score: float
    findings: list[str] = field(default_factory=list)
    metrics: dict[str, float | int | None] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "score": self.score,
            "findings": list(self.findings),
            "metrics": dict(self.metrics),
        }


_COMPONENT_LABELS = {"data": "数据", "adjust": "复权", "matching": "撮合"}


@dataclass
class AnchorDiagnostics:
    correlation: float
    threshold: float
    passed: bool
    components: dict[str, ComponentDiagnostics]
    ranked_suspects: list[str]
    primary_suspect: str | None
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        status = "通过" if self.passed else "未通过"
        lines = [f"锚点相关性 {self.correlation:.4f}（阈值 {self.threshold:.2f}）：{status}"]
        scores = "  ".join(
            f"{_COMPONENT_LABELS[name]}={self.components[name].score:.2f}"
            for name in ("data", "adjust", "matching")
        )
        lines.append(f"分项嫌疑：{scores}")
        if self.primary_suspect:
            lines.append(f"主嫌疑：{_COMPONENT_LABELS[self.primary_suspect]}")
        for name in ("data", "adjust", "matching"):
            for finding in self.components[name].findings[:3]:
                lines.append(f"- [{_COMPONENT_LABELS[name]}] {finding}")
        lines.extend(f"- {note}" for note in self.notes)
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "correlation": self.correlation,
            "threshold": self.threshold,
            "passed": self.passed,
            "primary_suspect": self.primary_suspect,
            "ranked_suspects": list(self.ranked_suspects),
            "components": {name: comp.to_dict() for name, comp in self.components.items()},
            "notes": list(self.notes),
        }


@dataclass
class AnchorResult:
    config: AnchorConfig
    nav: pd.Series
    benchmark: pd.Series
    portfolio_returns: pd.Series
    benchmark_returns: pd.Series
    correlation: float
    passed: bool
    trades: list[AnchorTrade]
    rebalances: list[RebalanceRecord]
    diagnostics: AnchorDiagnostics
    total_fees: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "config": {
                "start": self.config.start.isoformat(),
                "end": self.config.end.isoformat(),
                "initial_cash": self.config.initial_cash,
                "benchmark": self.config.benchmark,
                "correlation_threshold": self.config.correlation_threshold,
                "weighting": self.config.weighting,
            },
            "correlation": self.correlation,
            "passed": self.passed,
            "total_fees": self.total_fees,
            "final_nav": float(self.nav.iloc[-1]) if len(self.nav) else self.config.initial_cash,
            "nav": {cast(Any, ts).date().isoformat(): float(v) for ts, v in self.nav.items()},
            "benchmark": {
                cast(Any, ts).date().isoformat(): float(v) for ts, v in self.benchmark.items()
            },
            "trades": [trade.to_dict() for trade in self.trades],
            "rebalances": [record.to_dict() for record in self.rebalances],
            "diagnostics": self.diagnostics.to_dict(),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    def assert_gate(self, threshold: float | None = None) -> None:
        limit = self.config.correlation_threshold if threshold is None else threshold
        if not self.correlation > limit:
            raise AnchorGateError(self, limit)


class AnchorGateError(AssertionError):
    """锚点相关性未达标：携带可分项定位的诊断报告。"""

    def __init__(self, result: AnchorResult, threshold: float) -> None:
        self.result = result
        self.threshold = threshold
        super().__init__(
            f"锚点 gate 未通过：相关性 {result.correlation:.4f} <= {threshold:.2f}\n"
            f"{result.diagnostics.summary()}"
        )


# ---- 输入标准化 ----


def _prepare_bars(bars: pd.DataFrame) -> pd.DataFrame:
    if bars is None or bars.empty:
        raise ValueError("bars 为空")
    df = bars.copy()
    if "trade_date" not in df.columns:
        if "date" in df.columns:
            df = df.rename(columns={"date": "trade_date"})
        else:
            raise ValueError("bars 缺少 trade_date/date 列")
    missing = {"trade_date", "symbol", "open", "close"} - set(df.columns)
    if missing:
        raise ValueError(f"bars 缺少列 {sorted(missing)}")
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.normalize()
    df["symbol"] = df["symbol"].astype(str)
    df["open"] = pd.to_numeric(df["open"], errors="coerce")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = df.sort_values(["symbol", "trade_date"]).reset_index(drop=True)

    if "is_suspended" in df.columns:
        suspended = cast(pd.Series, df["is_suspended"]).fillna(False).astype(bool)
    elif "tradestatus" in df.columns:
        suspended = (
            cast(pd.Series, pd.to_numeric(df["tradestatus"], errors="coerce")).fillna(1).eq(0)
        )
    else:
        suspended = pd.Series(False, index=df.index)
    df["_suspended"] = suspended

    explicit_up = (
        cast(pd.Series, df["is_limit_up"]).fillna(False).astype(bool)
        if "is_limit_up" in df.columns
        else pd.Series(False, index=df.index)
    )
    explicit_down = (
        cast(pd.Series, df["is_limit_down"]).fillna(False).astype(bool)
        if "is_limit_down" in df.columns
        else pd.Series(False, index=df.index)
    )
    if "pre_close" in df.columns:
        pre_close = cast(pd.Series, pd.to_numeric(df["pre_close"], errors="coerce"))
    else:
        pre_close = cast(pd.Series, df.groupby("symbol", sort=False)["close"].shift(1))
    ratios = cast(pd.Series, df["symbol"].map(_limit_ratio))
    derived_up = cast(pd.Series, df["open"]) >= pre_close * (1 + ratios) - 1e-8
    derived_down = cast(pd.Series, df["open"]) <= pre_close * (1 - ratios) + 1e-8
    df["_limit_up"] = explicit_up | derived_up.fillna(False)
    df["_limit_down"] = explicit_down | derived_down.fillna(False)
    return cast(pd.DataFrame, df.drop_duplicates(subset=["trade_date", "symbol"], keep="last"))


def _prepare_benchmark(benchmark: pd.Series | pd.DataFrame) -> pd.Series:
    series: Any
    if isinstance(benchmark, pd.Series):
        series = pd.to_numeric(benchmark.copy(), errors="coerce")
    else:
        df = benchmark.copy()
        if "trade_date" not in df.columns and "date" in df.columns:
            df = df.rename(columns={"date": "trade_date"})
        missing = {"trade_date", "close"} - set(df.columns)
        if missing:
            raise ValueError(f"benchmark 缺少列 {sorted(missing)}")
        series = pd.Series(
            cast(Any, pd.to_numeric(df["close"], errors="coerce")).to_numpy(),
            index=pd.to_datetime(df["trade_date"]),
        )
    if series.empty:
        raise ValueError("benchmark 为空")
    idx = cast(Any, pd.DatetimeIndex(pd.to_datetime(series.index))).normalize()
    index = cast(pd.DatetimeIndex, idx)
    series = pd.Series(series.to_numpy(), index=index, name="benchmark", dtype=float)
    unique = ~series.index.duplicated(keep="last")
    return cast(pd.Series, series.loc[unique].dropna().sort_index())


def _prepare_members(members: pd.DataFrame) -> pd.DataFrame:
    if members is None or members.empty:
        return pd.DataFrame(columns=pd.Index(["snap_date", "symbol"]))
    df = members.copy()
    if "snap_date" not in df.columns and "date" in df.columns:
        df = df.rename(columns={"date": "snap_date"})
    missing = {"snap_date", "symbol"} - set(df.columns)
    if missing:
        raise ValueError(f"members 缺少列 {sorted(missing)}")
    df["snap_date"] = pd.to_datetime(df["snap_date"]).dt.normalize()
    df["symbol"] = df["symbol"].astype(str)
    cols = ["snap_date", "symbol"]
    if "weight" in df.columns:
        # weight 全 NaN 是常态（baostock 历史成分不披露权重），不能跟着 dropna 一起丢行
        df["weight"] = pd.to_numeric(df["weight"], errors="coerce")
        cols.append("weight")
    out: Any = (
        cast(pd.DataFrame, df[cols])
        .dropna(subset=["snap_date", "symbol"])
        .drop_duplicates(subset=cols[:2])
        .sort_values(by=["snap_date", "symbol"])
        .reset_index(drop=True)
    )
    return cast(pd.DataFrame, out)


def _prepare_weights(weights: pd.DataFrame | None) -> pd.DataFrame:
    """外部权重 → [snap_date, symbol, weight]，按 snap_date 升序供 as-of 取用。"""
    if weights is None or weights.empty:
        return pd.DataFrame(columns=pd.Index(["snap_date", "symbol", "weight"]))
    df = weights.copy()
    if "snap_date" not in df.columns and "date" in df.columns:
        df = df.rename(columns={"date": "snap_date"})
    missing = {"snap_date", "symbol", "weight"} - set(df.columns)
    if missing:
        raise ValueError(f"weights 缺少列 {sorted(missing)}")
    df["snap_date"] = pd.to_datetime(df["snap_date"]).dt.normalize()
    df["symbol"] = df["symbol"].astype(str)
    df["weight"] = pd.to_numeric(df["weight"], errors="coerce")
    out: Any = (
        cast(Any, df[["snap_date", "symbol", "weight"]].dropna())
        .query("weight > 0")
        .sort_values(by=["snap_date", "symbol"])
        .reset_index(drop=True)
    )
    return cast(pd.DataFrame, out)


def _weight_maps(
    member_df: pd.DataFrame,
    weight_df: pd.DataFrame,
    snapshot_dates: list[pd.Timestamp],
) -> tuple[dict[pd.Timestamp, dict[str, float]], int]:
    """每期成分快照对应的权重：优先用快照自带 weight，其次取最近一期外部权重。

    外部权重只有最新一期时，历史月份只能用「最近可得」的那一期近似（错向取未来权重会
    前视，所以允许向前一步但不跨期乱序），最大偏移天数随结果报出来。
    取不到任何权重就失败关闭——等权冒充加权会让「同口径对照组」这个实验失去意义。
    """
    has_own = "weight" in member_df.columns and bool(member_df["weight"].notna().any())
    if not has_own and weight_df.empty:
        raise ValueError(
            "weighting='snapshot' 需要成分权重：members 的 weight 全为空，且没有可用的外部权重"
        )
    external_dates = sorted(weight_df["snap_date"].unique()) if not weight_df.empty else []
    maps: dict[pd.Timestamp, dict[str, float]] = {}
    max_stale_days = 0
    for snap in snapshot_dates:
        if has_own:
            group: Any = member_df[(member_df["snap_date"] == snap) & member_df["weight"].notna()]
        else:
            asof = min(external_dates, key=lambda d: abs((snap - d).days))
            max_stale_days = max(max_stale_days, abs((snap - asof).days))
            group = weight_df[weight_df["snap_date"] == asof]
        maps[snap] = {str(row.symbol): float(row.weight) for row in group.itertuples()}
    if not any(maps.values()):
        raise ValueError("外部权重与成分快照零交集，snapshot 加权不可比")
    return maps, max_stale_days


def _target_weights(
    config: AnchorConfig,
    snap_ts: pd.Timestamp,
    tradable: list[str],
    weight_maps: Mapping[pd.Timestamp, Mapping[str, float]],
) -> dict[str, float]:
    """本次调仓每个可交易成分的目标权重（归一化到 1）。

    snapshot 口径下没有权重的可交易成分目标为 0（会被卖出）；覆盖率低于门禁就失败关闭，
    因为「市值加权对照」的意义全在权重完整，缺权重还硬跑出来的相关性问题归不到权重上。
    """
    if not tradable:
        return {}
    if config.weighting == "equal":
        return {symbol: 1.0 / len(tradable) for symbol in tradable}
    wmap = weight_maps.get(snap_ts, {})
    covered = {symbol: wmap[symbol] for symbol in tradable if symbol in wmap}
    coverage = len(covered) / len(tradable)
    if coverage < config.min_weight_coverage:
        raise ValueError(
            f"{pd.Timestamp(snap_ts).date()} 成分权重覆盖 {coverage:.1%}"
            f"（{len(covered)}/{len(tradable)}），低于 min_weight_coverage="
            f"{config.min_weight_coverage:.0%}，加权对照不可比"
        )
    total = float(sum(covered.values()))
    if total <= 0:
        raise ValueError(f"{pd.Timestamp(snap_ts).date()} 成分权重合计为非正数，无法归一化")
    return {symbol: (covered[symbol] / total if symbol in covered else 0.0) for symbol in tradable}


# ---- 锚点回测 ----


class AnchorBacktest:
    """沪深300 锚点：月度信号、次日开盘成交、零费用；等权或按成分权重（票 55）。"""

    def __init__(self, config: AnchorConfig) -> None:
        self.config = config

    def run(
        self,
        bars: pd.DataFrame,
        members: pd.DataFrame,
        benchmark: pd.Series | pd.DataFrame,
        weights: pd.DataFrame | None = None,
    ) -> AnchorResult:
        config = self.config
        bars_df = _prepare_bars(bars)
        member_df = _prepare_members(members)
        bench = _prepare_benchmark(benchmark)

        start_ts = _to_ts(config.start)
        end_ts = _to_ts(config.end)
        bench = bench.loc[(bench.index >= start_ts) & (bench.index <= end_ts)]
        if len(bench) < 2:
            raise ValueError("区间内基准指数数据不足（至少 2 个交易日）")
        trading_days = pd.DatetimeIndex(bench.index)

        open_tbl = cast(
            pd.DataFrame,
            bars_df.pivot_table(
                index="trade_date", columns="symbol", values="open", aggfunc="last"
            ),
        )
        close_tbl = cast(
            pd.DataFrame,
            bars_df.pivot_table(
                index="trade_date", columns="symbol", values="close", aggfunc="last"
            ),
        )
        susp_tbl = (
            cast(
                pd.DataFrame,
                bars_df.pivot_table(
                    index="trade_date", columns="symbol", values="_suspended", aggfunc="max"
                ),
            )
            .astype("boolean")
            .fillna(False)
            .astype(bool)
        )
        up_tbl = (
            cast(
                pd.DataFrame,
                bars_df.pivot_table(
                    index="trade_date", columns="symbol", values="_limit_up", aggfunc="max"
                ),
            )
            .astype("boolean")
            .fillna(False)
            .astype(bool)
        )
        down_tbl = (
            cast(
                pd.DataFrame,
                bars_df.pivot_table(
                    index="trade_date", columns="symbol", values="_limit_down", aggfunc="max"
                ),
            )
            .astype("boolean")
            .fillna(False)
            .astype(bool)
        )

        # 每月首个交易日为信号日；次一交易日开盘成交
        day_series = cast(pd.Series, pd.Series(trading_days.to_numpy(), index=trading_days))
        first_days = cast(pd.Series, day_series.groupby(trading_days.to_period("M")).min())
        signal_days = [
            cast(pd.Timestamp, pd.Timestamp(ts))
            for ts in first_days.to_list()
            if start_ts <= pd.Timestamp(ts) <= end_ts
        ]
        fill_map: dict[pd.Timestamp, pd.Timestamp | None] = {}
        for signal_ts in signal_days:
            pos = int(cast(int, trading_days.get_loc(signal_ts)))
            fill_map[signal_ts] = (
                cast(pd.Timestamp, trading_days[pos + 1]) if pos + 1 < len(trading_days) else None
            )
        fill_to_signal = {fill: signal for signal, fill in fill_map.items() if fill is not None}

        member_groups: dict[pd.Timestamp, set[str]] = {}
        for snap_ts, group in member_df.groupby("snap_date", sort=True):
            member_groups[cast(pd.Timestamp, pd.Timestamp(cast(Any, snap_ts)))] = set(
                group["symbol"]
            )
        snapshot_dates = sorted(member_groups)

        weight_maps: dict[pd.Timestamp, dict[str, float]] = {}
        weight_stale_days = 0
        if config.weighting == "snapshot":
            weight_maps, weight_stale_days = _weight_maps(
                member_df, _prepare_weights(weights), snapshot_dates
            )

        def snapshot_asof(signal_ts: pd.Timestamp) -> tuple[pd.Timestamp, set[str]] | None:
            eligible = [snap for snap in snapshot_dates if snap <= signal_ts]
            if not eligible:
                return None
            snap = eligible[-1]
            return snap, member_groups[snap]

        signal_snapshot = {signal: snapshot_asof(signal) for signal in signal_days}

        cash = float(config.initial_cash)
        holdings: dict[str, float] = {}
        last_close: dict[str, float] = {}
        nav_values: list[float] = []
        trades: list[AnchorTrade] = []
        rebalances: list[RebalanceRecord] = []

        held_obs = 0
        stale_obs = 0
        desired_orders = 0
        blocked_orders = 0
        missing_member_prices = 0
        target_member_obs = 0
        weight_errors: list[float] = []
        residual_weights: list[float] = []
        cash_scale_values: list[float] = []
        snapshot_sizes: list[int] = []
        snapshot_ages: list[int] = []
        months_without_snapshot = 0

        for signal_ts in signal_days:
            snapshot = signal_snapshot[signal_ts]
            if snapshot is None:
                months_without_snapshot += 1
            else:
                snapshot_ages.append(int((signal_ts - snapshot[0]).days))
                snapshot_sizes.append(len(snapshot[1]))
        total_months = len(signal_days)

        def mark_to_market(ts: pd.Timestamp) -> float:
            nonlocal held_obs, stale_obs
            value = cash
            for symbol, quantity in holdings.items():
                price = _lookup(close_tbl, ts, symbol)
                if price is not None:
                    last_close[symbol] = price
                else:
                    price = last_close.get(symbol)
                    if price is not None:
                        stale_obs += 1
                if price is None:
                    continue
                value += quantity * price
                held_obs += 1
            return value

        for ts in trading_days:
            if ts in fill_to_signal:
                signal_ts = fill_to_signal[ts]
                snapshot = signal_snapshot[signal_ts]
                members_today = snapshot[1] if snapshot is not None else set()
                member_prices: dict[str, float] = {}
                missing_symbols: list[str] = []
                for symbol in sorted(members_today):
                    price = _lookup(open_tbl, ts, symbol)
                    if price is None:
                        missing_symbols.append(symbol)
                    else:
                        member_prices[symbol] = price
                missing_count = len(missing_symbols)
                missing_member_prices += missing_count
                target_member_obs += len(members_today)

                open_prices = dict(member_prices)
                total_value = cash
                for symbol, quantity in holdings.items():
                    price = _lookup(open_tbl, ts, symbol)
                    if price is None:
                        price = last_close.get(symbol)
                    if price is not None:
                        open_prices[symbol] = price
                        total_value += quantity * price

                n_targets = len(member_prices)
                if n_targets == 0 or total_value <= 0:
                    rebalances.append(
                        RebalanceRecord(
                            signal_date=signal_ts.date(),
                            fill_date=ts.date(),
                            n_members=len(members_today),
                            n_targets=0,
                            n_traded=0,
                            n_blocked=0,
                            n_missing=missing_count,
                            turnover=0.0,
                            weight_error=0.0,
                            note="no_snapshot" if snapshot is None else "no_tradable_target",
                        )
                    )
                    nav_values.append(mark_to_market(ts))
                    continue

                target_weights = _target_weights(
                    config, cast(pd.Timestamp, snapshot[0]), list(member_prices), weight_maps
                )
                n_unweighted = sum(1 for symbol in member_prices if target_weights[symbol] <= 0.0)
                desired: dict[str, float] = {}
                blocked: dict[str, str] = {}
                for symbol, price in member_prices.items():
                    current = holdings.get(symbol, 0.0)
                    delta = total_value * target_weights[symbol] / price - current
                    if abs(delta) < 1e-10:
                        continue
                    desired_orders += 1
                    suspended = _flag(susp_tbl, ts, symbol)
                    if delta > 0 and suspended:
                        blocked[symbol] = "suspended"
                    elif delta > 0 and _flag(up_tbl, ts, symbol):
                        blocked[symbol] = "limit_up"
                    elif delta < 0 and suspended:
                        blocked[symbol] = "suspended"
                    elif delta < 0 and _flag(down_tbl, ts, symbol):
                        blocked[symbol] = "limit_down"
                    else:
                        desired[symbol] = delta

                for symbol, quantity in list(holdings.items()):
                    if symbol in member_prices or quantity <= 0:
                        continue
                    price = open_prices.get(symbol)
                    if price is None:
                        continue
                    desired_orders += 1
                    if _flag(susp_tbl, ts, symbol):
                        blocked[symbol] = "suspended"
                    elif _flag(down_tbl, ts, symbol):
                        blocked[symbol] = "limit_down"
                    else:
                        desired[symbol] = -quantity

                blocked_orders += len(blocked)
                traded_symbols: set[str] = set()
                notional = 0.0
                day_trades: list[AnchorTrade] = []

                for symbol, delta in list(desired.items()):
                    if delta >= 0:
                        continue
                    price = open_prices.get(symbol)
                    if price is None:
                        continue
                    quantity = min(-delta, holdings.get(symbol, 0.0))
                    if quantity <= 0:
                        continue
                    holdings[symbol] -= quantity
                    cash += quantity * price
                    notional += quantity * price
                    traded_symbols.add(symbol)
                    day_trades.append(
                        AnchorTrade(
                            signal_date=signal_ts.date(),
                            fill_date=ts.date(),
                            symbol=symbol,
                            side="sell",
                            quantity=quantity,
                            price=price,
                            notional=quantity * price,
                            target_weight=target_weights.get(symbol, 0.0),
                        )
                    )

                buy_items = [
                    (symbol, delta)
                    for symbol, delta in desired.items()
                    if delta > 0 and open_prices.get(symbol) is not None
                ]
                total_buy = sum(delta * open_prices[symbol] for symbol, delta in buy_items)
                scale = 1.0 if total_buy <= 0 else min(1.0, cash / total_buy)
                cash_scale_values.append(scale)
                for symbol, delta in buy_items:
                    price = open_prices[symbol]
                    quantity = delta * scale
                    cost = quantity * price
                    if cost > cash:
                        quantity = cash / price
                        cost = cash
                    if quantity <= 0:
                        continue
                    holdings[symbol] = holdings.get(symbol, 0.0) + quantity
                    cash -= cost
                    notional += cost
                    traded_symbols.add(symbol)
                    day_trades.append(
                        AnchorTrade(
                            signal_date=signal_ts.date(),
                            fill_date=ts.date(),
                            symbol=symbol,
                            side="buy",
                            quantity=quantity,
                            price=price,
                            notional=cost,
                            target_weight=target_weights.get(symbol, 0.0),
                        )
                    )

                for symbol in list(holdings):
                    if abs(holdings[symbol]) < 1e-12:
                        del holdings[symbol]

                actual_weights = {}
                for symbol, price in member_prices.items():
                    actual_weights[symbol] = holdings.get(symbol, 0.0) * price / total_value
                weight_error = float(
                    np.mean(
                        [
                            abs(actual_weights[symbol] - target_weights[symbol])
                            for symbol in member_prices
                        ]
                    )
                )
                residual = (
                    sum(
                        holdings.get(symbol, 0.0)
                        * open_prices.get(symbol, last_close.get(symbol, 0.0))
                        for symbol in holdings
                        if symbol not in member_prices
                    )
                    / total_value
                )

                trades.extend(day_trades)
                note_parts: list[str] = []
                if blocked:
                    note_parts.append("blocked:" + ",".join(sorted(set(blocked.values()))))
                if n_unweighted:
                    note_parts.append(f"unweighted:{n_unweighted}")
                rebalances.append(
                    RebalanceRecord(
                        signal_date=signal_ts.date(),
                        fill_date=ts.date(),
                        n_members=len(members_today),
                        n_targets=n_targets,
                        n_traded=len(traded_symbols),
                        n_blocked=len(blocked),
                        n_missing=missing_count,
                        turnover=0.5 * notional / total_value,
                        weight_error=weight_error,
                        note=";".join(note_parts),
                        n_unweighted=n_unweighted,
                    )
                )
                weight_errors.append(weight_error)
                residual_weights.append(float(residual))

                for symbol, _quantity in holdings.items():
                    if symbol not in last_close:
                        price = open_prices.get(symbol)
                        if price is not None:
                            last_close[symbol] = price

            nav_values.append(mark_to_market(ts))

        nav_series = pd.Series(nav_values, index=trading_days, name="nav", dtype=float)
        bench_series = bench.reindex(trading_days).astype(float)
        portfolio_returns = nav_series.pct_change(fill_method=None).fillna(0.0)
        benchmark_returns = bench_series.pct_change(fill_method=None).fillna(0.0)
        correlation = _pearson(portfolio_returns, benchmark_returns)
        passed = correlation > config.correlation_threshold

        diagnostics = _build_diagnostics(
            config=config,
            nav=nav_series,
            benchmark=bench_series,
            portfolio_returns=portfolio_returns,
            benchmark_returns=benchmark_returns,
            correlation=correlation,
            member_df=member_df,
            close_tbl=close_tbl,
            start_ts=start_ts,
            end_ts=end_ts,
            total_months=total_months,
            months_without_snapshot=months_without_snapshot,
            snapshot_sizes=snapshot_sizes,
            snapshot_ages=snapshot_ages,
            missing_member_prices=missing_member_prices,
            target_member_obs=target_member_obs,
            held_obs=held_obs,
            stale_obs=stale_obs,
            desired_orders=desired_orders,
            blocked_orders=blocked_orders,
            weight_errors=weight_errors,
            residual_weights=residual_weights,
            cash_scale_values=cash_scale_values,
            passed=passed,
        )

        if config.weighting == "snapshot":
            diagnostics.notes.append(
                f"权重口径 snapshot：成分权重逐期归一，"
                f"权重源与成分快照最大错期 {weight_stale_days} 天；"
                "当期无权的可交易成分目标权重为 0"
            )

        return AnchorResult(
            config=config,
            nav=nav_series,
            benchmark=bench_series,
            portfolio_returns=portfolio_returns,
            benchmark_returns=benchmark_returns,
            correlation=correlation,
            passed=passed,
            trades=trades,
            rebalances=rebalances,
            diagnostics=diagnostics,
            total_fees=float(sum(trade.fee for trade in trades)),
        )


# ---- 分项诊断 ----


def _build_diagnostics(
    *,
    config: AnchorConfig,
    nav: pd.Series,
    benchmark: pd.Series,
    portfolio_returns: pd.Series,
    benchmark_returns: pd.Series,
    correlation: float,
    member_df: pd.DataFrame,
    close_tbl: pd.DataFrame,
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    total_months: int,
    months_without_snapshot: int,
    snapshot_sizes: list[int],
    snapshot_ages: list[int],
    missing_member_prices: int,
    target_member_obs: int,
    held_obs: int,
    stale_obs: int,
    desired_orders: int,
    blocked_orders: int,
    weight_errors: list[float],
    residual_weights: list[float],
    cash_scale_values: list[float],
    passed: bool,
) -> AnchorDiagnostics:
    notes: list[str] = []

    # ---- 数据 ----
    coverage = 1.0 - months_without_snapshot / total_months if total_months > 0 else 0.0
    missing_price_ratio = (
        missing_member_prices / target_member_obs if target_member_obs > 0 else 0.0
    )
    stale_ratio = stale_obs / held_obs if held_obs > 0 else 0.0
    missing_bench_ratio = float(benchmark.reindex(nav.index).isna().mean())
    stale_snapshot_ratio = (
        sum(1 for age in snapshot_ages if age > config.max_snapshot_age_days) / len(snapshot_ages)
        if snapshot_ages
        else 0.0
    )
    size_anomaly = False
    size_deviation = 0.0
    if config.expected_size and snapshot_sizes:
        size_deviation = max(
            abs(size - config.expected_size) / config.expected_size for size in snapshot_sizes
        )
        size_anomaly = size_deviation > 0.20
    beta = _beta(portfolio_returns, benchmark_returns)

    data_findings: list[str] = []
    if months_without_snapshot > 0:
        data_findings.append(
            f"{months_without_snapshot}/{total_months} 个调仓月缺少可用成分快照"
            "（信号日无 snap_date<=T 的快照）"
        )
    if missing_price_ratio > 0:
        data_findings.append(
            f"调仓日成分开盘价缺失率 {missing_price_ratio:.2%}，"
            f"缺失 {missing_member_prices} 个成分日"
        )
    if stale_ratio > 0:
        data_findings.append(f"持仓收盘价缺失（前值填充）占比 {stale_ratio:.2%}")
    if missing_bench_ratio > 0:
        data_findings.append(f"基准指数缺失交易日占比 {missing_bench_ratio:.2%}")
    if stale_snapshot_ratio > 0:
        data_findings.append(
            f"{stale_snapshot_ratio:.0%} 的调仓使用了超过 {config.max_snapshot_age_days} 天的旧快照"
        )
    if size_anomaly:
        data_findings.append(
            f"成分数量偏离预期 {config.expected_size}（最大偏离 {size_deviation:.0%}），"
            "快照可能不完整"
        )
    if beta < 0:
        data_findings.append(f"组合对基准 beta={beta:.2f} 为负，疑似基准序列方向或成分口径错误")
    if nav.nunique() <= 1:
        notes.append("组合净值全程无波动（未建仓或全部未成交），相关性按 0 处理")

    data_score = max(
        min(1.0, missing_price_ratio / 0.05),
        min(1.0, missing_bench_ratio / 0.01),
        min(1.0, (1.0 - coverage) * 2.0),
        min(1.0, stale_ratio / 0.10),
        min(1.0, stale_snapshot_ratio / 0.50),
        1.0 if size_anomaly else 0.0,
        min(1.0, max(0.0, -beta) / 0.50),
    )

    # ---- 复权 ----
    member_symbols = set(member_df["symbol"].unique()) if not member_df.empty else set()
    member_cols = [col for col in close_tbl.columns if col in member_symbols]
    member_closes = close_tbl.loc[
        (close_tbl.index >= start_ts) & (close_tbl.index <= end_ts), member_cols
    ]
    member_returns = member_closes.pct_change(fill_method=None)
    extreme_count = 0
    extreme_ratio = 0.0
    max_abs_return = 0.0
    if member_cols:
        bounds = pd.Series({symbol: _hard_return_bound(symbol) for symbol in member_cols})
        extreme_mask = member_returns.abs().gt(bounds, axis=1)
        extreme_count = int(extreme_mask.sum().sum())
        observations = int(member_returns.notna().sum().sum())
        extreme_ratio = extreme_count / observations if observations > 0 else 0.0
        max_value = member_returns.abs().max().max()
        max_abs_return = float(max_value) if pd.notna(max_value) else 0.0

    symbol_corrs: list[float] = []
    bench_for_members = benchmark_returns.reindex(member_returns.index)
    for symbol in member_cols:
        series = member_returns[symbol].dropna()
        bench_common = bench_for_members.reindex(series.index).dropna()
        common = series.index.intersection(bench_common.index)
        if len(common) >= 20:
            symbol_corrs.append(_pearson(series.loc[common], bench_common.loc[common]))
    median_symbol_corr = float(np.median(symbol_corrs)) if symbol_corrs else None

    basket_returns = member_returns.mean(axis=1, skipna=True)
    vol_ratio = None
    common = basket_returns.dropna().index.intersection(bench_for_members.dropna().index)
    if len(common) >= 20:
        basket_common = basket_returns.loc[common]
        bench_common = bench_for_members.loc[common]
        if basket_common.std() > 0 and bench_common.std() > 0:
            vol_ratio = float(basket_common.std() / bench_common.std())

    adjust_findings: list[str] = []
    if extreme_count > 0:
        adjust_findings.append(
            f"检测到 {extreme_count} 个超出涨跌停硬边界的日收益"
            f"（占比 {extreme_ratio:.2%}，最大 {max_abs_return:.2%}），疑似未复权/复权错误"
        )
    if vol_ratio is not None and vol_ratio > 1.5:
        adjust_findings.append(
            f"成分等权组合波动率为基准的 {vol_ratio:.2f} 倍，疑似复权引入异常跳变"
        )
    if median_symbol_corr is not None:
        notes.append(
            f"信息：成分与基准的日收益中位相关性 {median_symbol_corr:.2f}"
            "（实测沪深300成分股该相关性的中位数即约 0.40、p95 约 0.60，"
            "对复权口径无判别力，仅作提示，见票 55）"
        )

    adjust_score = max(
        min(1.0, extreme_count / 3.0),
        min(1.0, max(0.0, (vol_ratio or 1.0) - 1.5) / 1.5),
    )

    # ---- 撮合 ----
    blocked_ratio = blocked_orders / desired_orders if desired_orders > 0 else 0.0
    weight_error_mean = float(np.mean(weight_errors)) if weight_errors else 0.0
    weight_error_max = float(np.max(weight_errors)) if weight_errors else 0.0
    residual_max = float(np.max(residual_weights)) if residual_weights else 0.0
    cash_scale_min = float(np.min(cash_scale_values)) if cash_scale_values else 1.0

    matching_findings: list[str] = []
    if blocked_ratio > 0:
        matching_findings.append(
            f"{blocked_orders}/{desired_orders} 笔调仓指令因停牌/涨跌停未能成交"
            f"（{blocked_ratio:.2%}）"
        )
    if weight_error_max > 0.01:
        matching_findings.append(
            f"调仓后目标权重平均偏离 {weight_error_mean:.2%}（最大 {weight_error_max:.2%}）"
        )
    if residual_max > 0.005:
        matching_findings.append(f"非目标持仓残留权重最高 {residual_max:.2%}（应清仓但被阻塞）")
    if cash_scale_min < 0.99:
        matching_findings.append(
            f"因卖出受阻导致买入资金不足，买入规模最小缩至 {cash_scale_min:.0%}"
        )

    matching_score = max(
        min(1.0, blocked_ratio / 0.10),
        min(1.0, weight_error_max / 0.05),
        min(1.0, residual_max / 0.02),
        min(1.0, (1.0 - cash_scale_min) / 0.05),
    )

    components = {
        "data": ComponentDiagnostics(
            name="data",
            score=_clamp01(data_score),
            findings=data_findings,
            metrics={
                "snapshot_coverage": coverage,
                "months_without_snapshot": months_without_snapshot,
                "missing_member_price_ratio": missing_price_ratio,
                "stale_price_ratio": stale_ratio,
                "missing_benchmark_ratio": missing_bench_ratio,
                "stale_snapshot_ratio": stale_snapshot_ratio,
                "snapshot_size_min": min(snapshot_sizes) if snapshot_sizes else None,
                "snapshot_size_max": max(snapshot_sizes) if snapshot_sizes else None,
                "benchmark_beta": beta,
            },
        ),
        "adjust": ComponentDiagnostics(
            name="adjust",
            score=_clamp01(adjust_score),
            findings=adjust_findings,
            metrics={
                "extreme_return_count": extreme_count,
                "extreme_return_ratio": extreme_ratio,
                "max_abs_daily_return": max_abs_return,
                "median_symbol_benchmark_corr": median_symbol_corr,
                "basket_vol_ratio": vol_ratio,
            },
        ),
        "matching": ComponentDiagnostics(
            name="matching",
            score=_clamp01(matching_score),
            findings=matching_findings,
            metrics={
                "blocked_order_ratio": blocked_ratio,
                "weight_error_mean": weight_error_mean,
                "weight_error_max": weight_error_max,
                "residual_weight_max": residual_max,
                "cash_scale_min": cash_scale_min,
            },
        ),
    }

    order = {"data": 0, "adjust": 1, "matching": 2}
    ranked = sorted(components, key=lambda name: (-components[name].score, order[name]))
    primary = (
        None
        if passed
        else next((name for name in ranked if components[name].score >= _SUSPECT_THRESHOLD), None)
    )
    if not passed and primary is None:
        notes.append("分项未发现显著异常，优先核对基准指数口径与成分快照准确性")

    return AnchorDiagnostics(
        correlation=correlation,
        threshold=config.correlation_threshold,
        passed=passed,
        components=components,
        ranked_suspects=ranked,
        primary_suspect=primary,
        notes=notes,
    )


def _beta(portfolio_returns: pd.Series, benchmark_returns: pd.Series) -> float:
    common = portfolio_returns.index.intersection(benchmark_returns.index)
    if len(common) < 2:
        return 0.0
    x = benchmark_returns.loc[common]
    y = portfolio_returns.loc[common]
    variance = float(x.var(ddof=0))
    if variance <= 0:
        return 0.0
    return float(y.cov(x) / variance)


def run_anchor(
    bars: pd.DataFrame,
    members: pd.DataFrame,
    benchmark: pd.Series | pd.DataFrame,
    *,
    start: date,
    end: date,
    initial_cash: float = 1_000_000.0,
    benchmark_code: str = "000300.SH",
    correlation_threshold: float = 0.95,
    expected_size: int | None = 300,
    weighting: str = "equal",
    weights: pd.DataFrame | None = None,
    min_weight_coverage: float = 0.90,
) -> AnchorResult:
    """便捷入口：一次运行锚点回测（不抛 gate 异常，调用方按需 assert）。"""
    config = AnchorConfig(
        start=start,
        end=end,
        initial_cash=initial_cash,
        benchmark=benchmark_code,
        correlation_threshold=correlation_threshold,
        expected_size=expected_size,
        weighting=weighting,
        min_weight_coverage=min_weight_coverage,
    )
    return AnchorBacktest(config).run(bars, members, benchmark, weights=weights)
