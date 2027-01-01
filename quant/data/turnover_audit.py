"""换手率单位自洽审计（票 56）。

入库口径只有一个：`daily_bar.turnover_rate` 是**小数**（0.0096 = 0.96%）。
`circ_mv = amount / turnover_rate / 1e8` 依赖它，单位一旦混进百分比就静默差 100 倍。

判据（不需要外部数据）：反算流通股本 `= amount / (turnover_rate × close)`。
真实流通股本不会在一年里变 100 倍，所以「某行 / 某年 与 自身其余历史 相差 ≥ 30 倍」
就是单位破了，不是行情。

盲区（必须明说，不算通过）：整只标的的全部历史都由同一个错源写入时，内部没有参照
——票 56 实测的 000001.SZ（2025/2026 两年中位反算股本都是 1.9 亿股，真实 194 亿股）。
这类只能靠外部锚（主源重抓）修，本模块把它分类成 `whole_series` 并报出来。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, cast

import numpy as np
import pandas as pd

from quant.core.numeric import numeric_series

# 30× 而不是 100×：解禁/增发能真实改变流通股本几倍，但换不到 30 倍；
# 而单位漂移恰好是 100×，落在判据正中。
OUTLIER_RATIO = 30.0
# 单日换手率作为小数不可能超过 100%；库里出现 >1 的行就是百分比口径直接写进来了
FRACTION_CEILING = 1.0
# 整只序列的换手率中位数 ≥ 10%（作为小数）在 A 股不现实，几乎只能是百分比口径
PERCENT_SUSPECT_MEDIAN = 0.10
# 2%~10% 这一段两种口径都可能，内部判不了，需要外部锚
AMBIGUOUS_MEDIAN = 0.02
MIN_ROWS = 20  # 太短的序列没有统计意义（新股、停牌长尾）


def _series_median_turnover(blocks: list[YearStats]) -> float:
    """标的自身换手率中位数（跨年）——判「整只序列是否落在百分比区间」用。"""
    values = [block.median_turnover for block in blocks if np.isfinite(block.median_turnover)]
    return float(np.median(values)) if values else float("nan")


def implied_float_shares(frame: pd.DataFrame) -> pd.Series:
    """反算流通股本（亿股）= 成交额 / (换手率 × 收盘价)。缺值返回 NaN，不外推。"""
    amount = numeric_series(frame["amount"])
    turnover = numeric_series(frame["turnover_rate"])
    close = numeric_series(frame["close"])
    with np.errstate(divide="ignore", invalid="ignore"):
        shares = amount / (turnover * close) / 1e8
    return pd.Series(shares, index=frame.index).replace(0, np.nan)


def find_ceiling_violations(frame: pd.DataFrame) -> pd.DataFrame:
    """越界行（`turnover_rate` 不在 [0, 1]）——审计与主链路门禁共用同一个定义。

    有越界行就意味着单位破了，而 `circ_mv = amount / turnover_rate` 会跟着静默差 100 倍。
    """
    if "turnover_rate" not in frame.columns:
        raise ValueError("日线缺 turnover_rate 列，无法校验口径")
    numeric = numeric_series(frame["turnover_rate"])
    mask = (numeric < 0) | (numeric > FRACTION_CEILING)
    return cast(pd.DataFrame, frame[mask])


@dataclass
class YearStats:
    """单标的 × 单一年份分区的换手率口径体检结果。"""

    symbol: str
    year: int
    rows: int
    median_turnover: float
    max_turnover: float
    rows_over_ceiling: int
    rows_outlier: int
    median_shares: float
    first_date: date | None = None
    last_date: date | None = None

    def ratio_to(self, anchor: float) -> float:
        if not anchor or not np.isfinite(anchor) or not np.isfinite(self.median_shares):
            return 1.0
        return self.median_shares / anchor


def audit_year_frame(symbol: str, year: int, frame: pd.DataFrame) -> YearStats:
    """对一只标的的一年度量：越界行 + 相对本年中位的离群行。"""
    if frame.empty:
        return YearStats(symbol, year, 0, float("nan"), float("nan"), 0, 0, float("nan"))
    turnover = numeric_series(frame["turnover_rate"])
    shares = implied_float_shares(frame)
    valid = cast(pd.Series, shares.loc[np.isfinite(shares)])
    anchor = float(valid.median()) if not valid.empty else float("nan")
    rows_outlier = 0
    if np.isfinite(anchor) and anchor > 0 and len(valid) >= MIN_ROWS:
        ratio = valid / anchor
        rows_outlier = int(((ratio >= OUTLIER_RATIO) | (ratio <= 1 / OUTLIER_RATIO)).sum())
    dates = pd.to_datetime(pd.Series(frame["date"]).reset_index(drop=True))
    return YearStats(
        symbol=symbol,
        year=int(year),
        rows=int(len(frame)),
        median_turnover=float(turnover.median()) if turnover.notna().any() else float("nan"),
        max_turnover=float(turnover.max()) if turnover.notna().any() else float("nan"),
        rows_over_ceiling=int((turnover > FRACTION_CEILING).sum()),
        rows_outlier=rows_outlier,
        median_shares=anchor,
        first_date=dates.min().date(),
        last_date=dates.max().date(),
    )


def _symbol_from_path(path: Path) -> str:
    return path.stem.removeprefix("symbol=")


def scan_store(
    data_dir: Path,
    *,
    years: list[int] | None = None,
    symbols: set[str] | None = None,
    limit: int | None = None,
) -> list[YearStats]:
    """流式扫描日线分区（只读 date/close/amount/turnover_rate 四列）。"""
    root = Path(data_dir) / "daily"
    stats: list[YearStats] = []
    for year_dir in sorted(root.glob("year=*")):
        year = int(year_dir.name.split("=")[1])
        if years and year not in years:
            continue
        for path in sorted(year_dir.glob("symbol=*.parquet")):
            symbol = _symbol_from_path(path)
            if symbols is not None and symbol not in symbols:
                continue
            frame = pd.read_parquet(path, columns=["date", "close", "amount", "turnover_rate"])
            stats.append(audit_year_frame(symbol, year, frame))
            if limit is not None and len(stats) >= limit:
                return stats
    return stats


@dataclass
class StoreAudit:
    """全库审计汇总：能判的判，判不了的显式列出来。"""

    rows: int = 0
    files: int = 0
    symbols: int = 0
    rows_over_ceiling: int = 0
    rows_within_year_outlier: int = 0
    year_blocks_flagged: int = 0
    symbols_needing_external_anchor: int = 0
    symbols_ambiguous_anchor: int = 0
    percent_suspect_symbols: list[str] = field(default_factory=list)
    year_block_symbols: list[str] = field(default_factory=list)
    ambiguous_symbols: list[str] = field(default_factory=list)
    flagged: list[dict[str, Any]] = field(default_factory=list)
    samples: list[dict[str, Any]] = field(default_factory=list)

    @property
    def anomalies(self) -> int:
        return (
            self.rows_over_ceiling
            + self.rows_within_year_outlier
            + self.year_blocks_flagged
            + self.symbols_needing_external_anchor
        )

    @property
    def needs_refetch_symbols(self) -> set[str]:
        """阶段 B 该重抓的标的：歪块标的 + 整只序列无可信参照的标的。

        这两类都不是「离群行」能表达的：歪块是整年齐步走（年内自洽，离群判据抓不到），
        后者内部根本没有参照。离线换算只能改「可证越界」的行，其余必须由主源重抓定案
        ——重抓本身就是外部锚，跑完仍歪的才能判为真实流通股本变化（票 56）。
        """
        return set(self.year_block_symbols) | set(self.percent_suspect_symbols)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def audit_store(
    data_dir: Path,
    *,
    years: list[int] | None = None,
    symbols: set[str] | None = None,
    limit: int | None = None,
) -> StoreAudit:
    """扫描 + 汇总的一步式入口。"""
    return summarize(scan_store(data_dir, years=years, symbols=symbols, limit=limit))


def summarize(stats: list[YearStats]) -> StoreAudit:
    """跨年对照 + 绝对区间分类。

    跨年对照抓「某几年被错源整块写歪」（内部可判）；
    绝对区间抓「整只序列都歪」（内部无参照，只能靠主源重抓，显式报出来而不是放过）。
    """
    by_symbol: dict[str, list[YearStats]] = defaultdict(list)
    for item in stats:
        by_symbol[item.symbol].append(item)

    result = StoreAudit(
        rows=sum(item.rows for item in stats),
        files=len(stats),
        symbols=len(by_symbol),
        rows_over_ceiling=sum(item.rows_over_ceiling for item in stats),
        rows_within_year_outlier=sum(item.rows_outlier for item in stats),
    )

    for symbol, blocks in by_symbol.items():
        global_median = _series_median_turnover(blocks)
        for block in blocks:
            others = [
                other.median_shares
                for other in blocks
                if other is not block and np.isfinite(other.median_shares)
            ]
            if len(others) < 2 or not np.isfinite(block.median_shares):
                continue
            anchor = float(np.median(others))
            ratio = block.ratio_to(anchor)
            if 1 / OUTLIER_RATIO < ratio < OUTLIER_RATIO:
                continue
            result.year_blocks_flagged += 1
            if symbol not in result.year_block_symbols:
                result.year_block_symbols.append(symbol)
            result.flagged.append(
                {
                    "symbol": symbol,
                    "year": block.year,
                    "rows": block.rows,
                    "median_shares_yi": round(block.median_shares, 3),
                    "other_years_median_yi": round(anchor, 3),
                    "ratio": round(ratio, 2),
                    "kind": "year_block",
                }
            )
        # 整只序列同向偏移：内部无参照，用换手率绝对区间判「需要外部锚」
        if not np.isfinite(global_median):
            continue
        if global_median >= PERCENT_SUSPECT_MEDIAN:
            result.symbols_needing_external_anchor += 1
            result.percent_suspect_symbols.append(symbol)
        elif global_median >= AMBIGUOUS_MEDIAN:
            # 2%~10% 这段两种口径都可能：内部判不了，也不许当成「已验证正常」。
            # 名单要留下——只有拿得出标的号，才可能逐个去主源对照（票 56）。
            result.symbols_ambiguous_anchor += 1
            result.ambiguous_symbols.append(symbol)

    result.samples = [_sample_row(item) for item in _worst_blocks(stats)]
    return result


def yearly_summary(stats: list[YearStats]) -> list[dict[str, Any]]:
    """按年汇总行数 / >1 行数 / 年内离群行数——票 56 文档里的污染表就是它。"""
    buckets: dict[int, dict[str, int]] = defaultdict(
        lambda: {"rows": 0, "over_ceiling": 0, "outlier": 0, "symbols": 0}
    )
    for item in stats:
        bucket = buckets[item.year]
        bucket["rows"] += item.rows
        bucket["over_ceiling"] += item.rows_over_ceiling
        bucket["outlier"] += item.rows_outlier
        bucket["symbols"] += 1
    return [{"year": year, **buckets[year]} for year in sorted(buckets)]


def _sample_row(item: YearStats) -> dict[str, Any]:
    return {
        "symbol": item.symbol,
        "year": item.year,
        "rows": item.rows,
        "median_turnover": _round(item.median_turnover, 6),
        "max_turnover": _round(item.max_turnover, 6),
        "rows_over_ceiling": item.rows_over_ceiling,
        "rows_outlier": item.rows_outlier,
        "median_shares_yi": _round(item.median_shares, 3),
    }


def _round(value: float, digits: int) -> float | None:
    return None if not np.isfinite(value) else round(value, digits)


def _worst_blocks(stats: list[YearStats], top: int = 20) -> list[YearStats]:
    return sorted(
        stats,
        key=lambda value: value.rows_over_ceiling + value.rows_outlier,
        reverse=True,
    )[:top]


def repair_targets(
    stats: list[YearStats],
    extra_symbols: Iterable[str] = (),
) -> dict[str, tuple[date, date]]:
    """需要修复的标的 → 库里覆盖的日期区间（主源重抓的拉取范围）。

    命中任一条件即入选：有 >1 的行、有年内离群行、`extra_symbols`（跨年歪块 +
    整只序列无可信参照，见 `StoreAudit.needs_refetch_symbols`）。
    重抓本身就是外部锚，所以「整年齐步走」和「整只序列都歪」也走同一条路。
    """
    by_symbol: dict[str, list[YearStats]] = defaultdict(list)
    for item in stats:
        by_symbol[item.symbol].append(item)
    targets = {item.symbol for item in stats if item.rows_over_ceiling or item.rows_outlier} | set(
        extra_symbols
    )
    ranges: dict[str, tuple[date, date]] = {}
    for symbol in sorted(targets):
        blocks = [item for item in by_symbol.get(symbol, []) if item.first_date and item.last_date]
        if not blocks:
            continue
        ranges[symbol] = (
            min(item.first_date for item in blocks if item.first_date is not None),
            max(item.last_date for item in blocks if item.last_date is not None),
        )
    return ranges
