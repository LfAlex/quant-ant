"""因子诊断套件：IC/分层/衰减/参数高原 + 幽灵值体检。

规格：详细设计 §6.4
- Pearson/Spearman IC
- IC 均值/σ/IR/IC>0 占比
- 十分组分层回测（各层 1/5/20 日平均收益）
- 衰减曲线（1/5/10/20 日）
- 参数高原（核心参数 ±20% 性能波动）
- 滚动 IC/IR（1y/6m/3m）
- 滚动不达标标记 status=review
- 幽灵值体检（票 54）：逐因子「有值 ∩ 当日无 bar」的标的数与占比
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd
from scipy import stats

from quant.factor.registry import CATEGORY_TECH
from quant.factor.storage import factor_path


@dataclass
class ICStats:
    """IC 统计量。"""

    ic_mean: float
    ic_std: float
    ir: float  # IC_mean / IC_std
    ic_positive_ratio: float  # IC > 0 占比
    n_periods: int


@dataclass
class DecileReturns:
    """十分组收益。"""

    decile_means: dict[int, float] = field(default_factory=dict)  # 首期持有期：decile → mean
    holding_periods: list[int] = field(default_factory=list)  # [1, 5, 20]
    decile_means_by_period: dict[int, dict[int, float]] = field(default_factory=dict)


@dataclass
class DecayCurve:
    """衰减曲线。"""

    decay_ic: dict[int, float] = field(default_factory=dict)  # horizon → IC
    horizons: list[int] = field(default_factory=list)  # [1, 5, 10, 20]


@dataclass
class ParameterPlateau:
    """参数高原分析。"""

    base_params: dict[str, Any] = field(default_factory=dict)
    variations: dict[str, dict[str, float]] = field(default_factory=dict)
    # param_name → {"-20%": perf, "base": perf, "+20%": perf}


@dataclass
class RollingDiagnostics:
    """滚动诊断结果。"""

    rolling_ic: pd.DataFrame = field(default_factory=pd.DataFrame)  # date → IC
    rolling_ir: pd.DataFrame = field(default_factory=pd.DataFrame)  # date → IR
    review_flags: list[pd.Timestamp] = field(default_factory=list)  # dates where status=review


def compute_ic(
    factor_values: pd.DataFrame,
    forward_returns: pd.DataFrame,
    method: str = "pearson",
) -> pd.Series:
    """计算 IC 序列。

    factor_values: date × symbol
    forward_returns: date × symbol
    method: "pearson" or "spearman"
    """
    if not isinstance(factor_values.index, pd.DatetimeIndex):
        factor_values = factor_values.copy()
        factor_values.index = pd.to_datetime(factor_values.index)
    if not isinstance(forward_returns.index, pd.DatetimeIndex):
        forward_returns = forward_returns.copy()
        forward_returns.index = pd.to_datetime(forward_returns.index)

    common_dates = factor_values.index.intersection(forward_returns.index)
    if common_dates.empty:
        return pd.Series(dtype=float)

    ic_values = []
    for dt in common_dates:
        f = factor_values.loc[dt].dropna()
        r = forward_returns.loc[dt].dropna()
        common = f.index.intersection(r.index)
        if len(common) < 3:
            ic_values.append(np.nan)
            continue

        f_vals = f[common].values
        r_vals = r[common].values

        if method == "spearman":
            ic, _ = stats.spearmanr(f_vals, r_vals)
        else:
            ic, _ = stats.pearsonr(f_vals, r_vals)

        ic_values.append(ic)

    return pd.Series(ic_values, index=common_dates, name="IC")


def compute_ic_stats(ic_series: pd.Series) -> ICStats:
    """计算 IC 统计量。"""
    valid = ic_series.dropna()
    if valid.empty:
        return ICStats(ic_mean=0.0, ic_std=0.0, ir=0.0, ic_positive_ratio=0.0, n_periods=0)

    ic_mean = float(valid.mean())
    ic_std = float(valid.std())
    ir = ic_mean / ic_std if ic_std > 0 else 0.0
    ic_positive_ratio = (valid > 0).sum() / len(valid)

    return ICStats(
        ic_mean=ic_mean,
        ic_std=ic_std,
        ir=ir,
        ic_positive_ratio=ic_positive_ratio,
        n_periods=len(valid),
    )


def compute_decile_returns(
    factor_values: pd.DataFrame,
    prices: pd.DataFrame,
    holding_periods: list[int] | None = None,
) -> DecileReturns:
    """十分组分层回测。

    factor_values: date × symbol
    prices: date × symbol (hfq close)
    holding_periods: [1, 5, 20] days
    """
    if holding_periods is None:
        holding_periods = [1, 5, 20]

    common_dates = factor_values.index.intersection(prices.index)
    if common_dates.empty:
        return DecileReturns()

    decile_sums: dict[int, dict[int, float]] = {
        hp: {d: 0.0 for d in range(1, 11)} for hp in holding_periods
    }
    decile_counts: dict[int, dict[int, int]] = {
        hp: {d: 0 for d in range(1, 11)} for hp in holding_periods
    }

    for i, dt in enumerate(common_dates):
        f = factor_values.loc[dt].dropna()
        if f.empty or len(f) < 10:
            continue

        deciles = (cast(pd.Series, pd.qcut(f, q=10, labels=False, duplicates="drop")) + 1).dropna()
        if deciles.empty:
            continue

        for hp in holding_periods:
            if i + hp >= len(common_dates):
                continue
            future_dt = common_dates[i + hp]
            if future_dt not in prices.index:
                continue

            p_now = prices.loc[dt]
            p_future = prices.loc[future_dt]
            returns = (p_future - p_now) / p_now.replace(0, np.nan)

            for sym in f.index:
                if sym not in deciles.index or sym not in returns.index:
                    continue
                d = int(deciles[sym])
                r = returns[sym]
                if pd.notna(r):
                    decile_sums[hp][d] += r
                    decile_counts[hp][d] += 1

    decile_means_by_period: dict[int, dict[int, float]] = {}
    for hp in holding_periods:
        means: dict[int, float] = {}
        for d in range(1, 11):
            if decile_counts[hp][d] > 0:
                means[d] = decile_sums[hp][d] / decile_counts[hp][d]
            else:
                means[d] = 0.0
        decile_means_by_period[hp] = means

    # decile_means 保留首期持有期的口径，避免多持有期互相覆盖。
    primary = holding_periods[0] if holding_periods else None
    return DecileReturns(
        decile_means=decile_means_by_period[primary] if primary is not None else {},
        holding_periods=holding_periods,
        decile_means_by_period=decile_means_by_period,
    )


def compute_decay_curve(
    factor_values: pd.DataFrame,
    prices: pd.DataFrame,
    horizons: list[int] | None = None,
) -> DecayCurve:
    """衰减曲线：不同持有期的 IC。"""
    if horizons is None:
        horizons = [1, 5, 10, 20]

    decay_ic: dict[int, float] = {}
    for hp in horizons:
        forward_ret = prices.pct_change(hp).shift(-hp)
        ic_series = compute_ic(factor_values, forward_ret, method="spearman")
        ic_stats = compute_ic_stats(ic_series)
        decay_ic[hp] = ic_stats.ic_mean

    return DecayCurve(decay_ic=decay_ic, horizons=horizons)


def compute_parameter_plateau(
    factor_func,
    data: Any,
    base_params: dict[str, Any],
    param_name: str,
    performance_metric: str = "ic_mean",
    *,
    forward_returns: pd.DataFrame,
) -> ParameterPlateau:
    """参数高原分析：核心参数 ±20% 相对基准收益的 IC 波动。"""
    base_val = base_params.get(param_name)
    if base_val is None:
        return ParameterPlateau()

    variations: dict[str, dict[str, float]] = {}

    for factor in [0.8, 1.0, 1.2]:
        new_val = base_val * factor
        new_params = base_params.copy()
        new_params[param_name] = new_val

        result = factor_func(data, new_params)
        # 必须拿参数变体去对真实未来收益算 IC；用 result 和自身求相关恒为 1。
        ic_series = compute_ic(result, forward_returns, method="spearman")
        ic_stats = compute_ic_stats(ic_series)

        perf = getattr(ic_stats, performance_metric, 0.0)
        variations[f"{factor:.0%}"] = {param_name: new_val, performance_metric: perf}

    return ParameterPlateau(base_params=base_params, variations=variations)


def compute_rolling_diagnostics(
    factor_values: pd.DataFrame,
    forward_returns: pd.DataFrame,
    windows: list[str] | None = None,
) -> RollingDiagnostics:
    """滚动 IC/IR（1y/6m/3m）。"""
    if windows is None:
        windows = ["252", "126", "63"]

    ic_series = compute_ic(factor_values, forward_returns, method="spearman")

    rolling_ic = pd.DataFrame()
    rolling_ir = pd.DataFrame()
    review_flags: list[pd.Timestamp] = []

    for window in windows:
        rolling_mean = ic_series.rolling(window=int(window)).mean()
        rolling_std = ic_series.rolling(window=int(window)).std()
        rolling_ir_val = rolling_mean / rolling_std.replace(0, np.nan)

        rolling_ic[window] = rolling_mean
        rolling_ir[window] = rolling_ir_val

    for dt in ic_series.index:
        rank_ic_3m = rolling_ic.loc[dt, "63"] if "63" in rolling_ic.columns else np.nan
        ir_3m = rolling_ir.loc[dt, "63"] if "63" in rolling_ir.columns else np.nan

        if pd.notna(rank_ic_3m) and pd.notna(ir_3m) and (rank_ic_3m < 0.02 or ir_3m < 0.5):
            review_flags.append(cast(pd.Timestamp, dt))

    return RollingDiagnostics(
        rolling_ic=rolling_ic,
        rolling_ir=rolling_ir,
        review_flags=review_flags,
    )


def store_diagnostics(
    data_dir: Path,
    factor_name: str,
    ic_stats: ICStats,
    decile_returns: DecileReturns | None = None,
    decay_curve: DecayCurve | None = None,
    rolling_diag: RollingDiagnostics | None = None,
    parameter_plateau: ParameterPlateau | None = None,
) -> None:
    """诊断结果落盘 Parquet。"""
    diag_dir = data_dir / "diagnostics" / factor_name
    diag_dir.mkdir(parents=True, exist_ok=True)

    ic_df = pd.DataFrame(
        [
            {
                "ic_mean": ic_stats.ic_mean,
                "ic_std": ic_stats.ic_std,
                "ir": ic_stats.ir,
                "ic_positive_ratio": ic_stats.ic_positive_ratio,
                "n_periods": ic_stats.n_periods,
            }
        ]
    )
    ic_df.to_parquet(diag_dir / "ic_stats.parquet", index=False)

    if decile_returns:
        dr_df = pd.DataFrame([decile_returns.decile_means])
        dr_df.to_parquet(diag_dir / "decile_returns.parquet", index=False)
        by_period = decile_returns.decile_means_by_period
        if by_period:
            rows = [{"holding_period": hp, **means} for hp, means in sorted(by_period.items())]
            pd.DataFrame(rows).to_parquet(
                diag_dir / "decile_returns_by_period.parquet", index=False
            )

    if decay_curve:
        dc_df = pd.DataFrame([decay_curve.decay_ic])
        dc_df.to_parquet(diag_dir / "decay_curve.parquet", index=False)

    if rolling_diag:
        rolling_diag.rolling_ic.to_parquet(diag_dir / "rolling_ic.parquet")
        rolling_diag.rolling_ir.to_parquet(diag_dir / "rolling_ir.parquet")

        if rolling_diag.review_flags:
            flags_df = pd.DataFrame({"review_date": rolling_diag.review_flags})
            flags_df.to_parquet(diag_dir / "review_flags.parquet", index=False)

    if parameter_plateau is not None:
        (diag_dir / "parameter_plateau.json").write_text(
            json.dumps(
                {
                    "base_params": parameter_plateau.base_params,
                    "variations": parameter_plateau.variations,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


def load_diagnostics(data_dir: Path, factor_name: str) -> dict[str, Any]:
    """加载诊断结果。"""
    diag_dir = data_dir / "diagnostics" / factor_name
    result: dict[str, Any] = {}

    ic_path = diag_dir / "ic_stats.parquet"
    if ic_path.exists():
        result["ic_stats"] = pd.read_parquet(ic_path)

    dr_path = diag_dir / "decile_returns.parquet"
    if dr_path.exists():
        result["decile_returns"] = pd.read_parquet(dr_path)

    drp_path = diag_dir / "decile_returns_by_period.parquet"
    if drp_path.exists():
        result["decile_returns_by_period"] = pd.read_parquet(drp_path)

    dc_path = diag_dir / "decay_curve.parquet"
    if dc_path.exists():
        result["decay_curve"] = pd.read_parquet(dc_path)

    ric_path = diag_dir / "rolling_ic.parquet"
    if ric_path.exists():
        result["rolling_ic"] = pd.read_parquet(ric_path)

    rir_path = diag_dir / "rolling_ir.parquet"
    if rir_path.exists():
        result["rolling_ir"] = pd.read_parquet(rir_path)

    rf_path = diag_dir / "review_flags.parquet"
    if rf_path.exists():
        result["review_flags"] = pd.read_parquet(rf_path)

    pp_path = diag_dir / "parameter_plateau.json"
    if pp_path.exists():
        result["parameter_plateau"] = json.loads(pp_path.read_text(encoding="utf-8"))

    return result


# ---------------------------------------------------------------- 幽灵值体检（票 54）

PHANTOM_SAMPLE_LIMIT = 8


@dataclass(frozen=True)
class PhantomRow:
    """单个因子当日的「因子有值 ∩ 当日无 bar」统计。"""

    factor: str
    category: str
    valued: int  # 当日截面有值的标的数（分区只落非 NaN，行数即有值数）
    phantom: int  # 其中当日没有 bar 的标的数
    ratio: float  # phantom / valued：该因子截面里有多少比例是冒充今日值的
    sample: list[str] = field(default_factory=list)
    defect: bool = False  # 只有量价类算缺陷；基本面 carry-forward 语义可接受

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor": self.factor,
            "category": self.category,
            "valued": self.valued,
            "phantom": self.phantom,
            "ratio": round(self.ratio, 6),
            "sample": list(self.sample),
            "defect": self.defect,
        }


@dataclass(frozen=True)
class PhantomAudit:
    """一次逐因子幽灵值体检。"""

    trade_date: date
    bars: int  # 当日有 bar 的标的数（分母口径，票 51 的「宇宙基准」）
    rows: list[PhantomRow] = field(default_factory=list)

    @property
    def defects(self) -> list[PhantomRow]:
        """量价类仍有幽灵值 ⇒ 缺陷。"""
        return [row for row in self.rows if row.defect and row.phantom > 0]

    @property
    def reported(self) -> list[PhantomRow]:
        """非量价类的幽灵值：只报告，不是缺陷。"""
        return [row for row in self.rows if not row.defect and row.phantom > 0]

    def by_category(self) -> dict[str, list[PhantomRow]]:
        grouped: dict[str, list[PhantomRow]] = {}
        for row in self.rows:
            grouped.setdefault(row.category, []).append(row)
        return grouped

    def describe(self) -> str:
        lines = [f"{self.trade_date} 当日有 bar {self.bars} 只"]
        for row in sorted(self.rows, key=lambda item: (-item.phantom, item.factor)):
            if row.phantom == 0:
                continue
            flag = "缺陷" if row.defect else "仅报告"
            lines.append(
                f"- {row.category}/{row.factor}：有值 {row.valued} 只，"
                f"无 bar 却有值 {row.phantom} 只（{row.ratio:.4%}，{flag}）{row.sample[:4]}"
            )
        if len(lines) == 1:
            lines.append("- 全部因子幽灵值为 0")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "bars": self.bars,
            "defects": [row.to_dict() for row in self.defects],
            "reported": [row.to_dict() for row in self.reported],
            "rows": [row.to_dict() for row in self.rows],
        }


def symbols_with_bars(data_dir: Path | str, trade_date: date) -> set[str]:
    """当日有日线 bar 的 symbol 集合（duckdb 扫 `daily/year=YYYY` 单个分区）。

    symbol 不在文件内容里而在文件名上（只有 `year=*` 是 hive 目录分区），
    故走 `filename` + regexp 提取；实测全市场一年分区约 10 秒。
    """
    root = Path(data_dir) / "daily" / f"year={trade_date.year}"
    if not root.is_dir():
        return set()
    try:
        import duckdb
    except ImportError:
        raise RuntimeError("DuckDB 未安装，无法读取日线分区") from None

    conn = duckdb.connect()
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT regexp_extract(filename, 'symbol=([^/]+)[.]parquet$', 1) AS symbol
            FROM read_parquet(?, hive_partitioning=true, filename=true)
            WHERE date = ?
            """,
            (str(root / "symbol=*.parquet"), trade_date),
        ).fetchall()
    finally:
        conn.close()
    return {str(row[0]) for row in rows if row[0]}


def phantom_values(
    data_dir: Path | str,
    trade_date: date,
    *,
    categories: Mapping[str, str],
    factor_names: Sequence[str] | None = None,
    bars: set[str] | None = None,
    sample_limit: int = PHANTOM_SAMPLE_LIMIT,
) -> PhantomAudit:
    """逐因子统计「因子有值 ∩ 当日无 bar」的标的数与占比，按 `category` 分组。

    `categories` 是因子名 → 类别（来自 `factor_registry`，本模块不碰 PG）。量价类
    记 `defect=True`（票 54 的整改对象），其余类别只报告——基本面的 PIT
    carry-forward 是设计语义，不是缺陷。
    """
    root = Path(data_dir)
    universe = symbols_with_bars(root, trade_date) if bars is None else set(bars)
    rows: list[PhantomRow] = []
    for name in list(dict.fromkeys(factor_names or sorted(categories))):
        path = factor_path(root, name, trade_date)
        if not path.is_file():
            continue
        symbols = set(pd.read_parquet(path, columns=["symbol"])["symbol"].astype(str))
        category = str(categories.get(name, "unknown"))
        phantom = sorted(symbols - universe)
        valued = len(symbols)
        rows.append(
            PhantomRow(
                factor=name,
                category=category,
                valued=valued,
                phantom=len(phantom),
                ratio=(len(phantom) / valued) if valued else 0.0,
                sample=phantom[:sample_limit],
                defect=category == CATEGORY_TECH,
            )
        )
    return PhantomAudit(trade_date=trade_date, bars=len(universe), rows=rows)
