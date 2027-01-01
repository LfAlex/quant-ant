"""指数成分权重：为锚点的「同口径对照组」派生流通市值权重（票 55）。

真实指数（000300.SH）是流通市值加权，而 baostock 的历史成分快照不披露权重
（`weight` 全空），所以等权组合与被比较指数之间天然差一个规模因子。本模块按成分
快照构造一份可复现的市值权重建：

    circ_mv ∝ amount / turnover_rate

`amount` 与 `turnover_rate` 都是原始口径、不经复权引擎改写，所以这份权重**不能用来
自证复权正确**，只用来把等权组合换成市值加权组合。换手率的双源量纲差（票 56：
akshare 口径是比率、baostock 入库口径曾被写成百分数）在快照内归一化后会被约掉，
前提是同一快照内各标的的隐含常数一致；因此派生时一并产出体检表（覆盖率、分源样本、
换手率量级），由调用方按门禁决定是否可用。
"""

from __future__ import annotations

from datetime import date
from typing import Any, cast

import pandas as pd

from quant.core.numeric import numeric_series

WEIGHT_LOOKBACK_DAYS = 20
WEIGHT_COLUMNS = ["snap_date", "symbol", "weight"]
AUDIT_COLUMNS = [
    "snap_date",
    "n_members",
    "n_covered",
    "coverage",
    "n_akshare",
    "n_baostock",
    "n_other_source",
    "median_turnover_akshare",
    "median_turnover_baostock",
    "turnover_scale_flag",
]

SOURCE_BUCKETS = ("akshare", "baostock")

# 两源换手率量纲不同（比率 vs 百分数），中位倍差超过该值即判定「跨源不可比」
UNIT_SCALE_RATIO = 5.0

SCALE_SINGLE_SOURCE = "single_source"
SCALE_MIXED = "mixed"
SCALE_CONSISTENT = "consistent"


def _empty(columns: list[str]) -> pd.DataFrame:
    return pd.DataFrame(columns=pd.Index(columns))


def _source_bucket(value: object) -> str:
    text = str(value or "").lower()
    for bucket in SOURCE_BUCKETS:
        if bucket in text:
            return bucket
    return "other"


def _snapshot_audit(snap: pd.Timestamp, member_symbols: list[str], last: pd.DataFrame) -> dict:
    """单个快照的体检行：覆盖率按「有市值代理的成分只数」算。"""
    if last.empty:
        turnover = pd.Series(dtype="float64")
        buckets = pd.Series(dtype=object)
    else:
        indexed = last.set_index("symbol")
        turnover = numeric_series(indexed["turnover_rate"]).abs().reindex(member_symbols)
        buckets = indexed["src"].reindex(member_symbols)

    medians: dict[str, float] = {}
    counts: dict[str, int] = {}
    for bucket in SOURCE_BUCKETS:
        picked = cast(pd.Series, turnover[(buckets == bucket) & turnover.notna()])
        medians[bucket] = float(picked.median()) if len(picked) else float("nan")
        counts[bucket] = int(len(picked))
    ak, bs = medians["akshare"], medians["baostock"]
    if counts["akshare"] == 0 or counts["baostock"] == 0:
        scale_flag = SCALE_SINGLE_SOURCE
    elif max(ak, bs) / max(min(ak, bs), 1e-12) > UNIT_SCALE_RATIO:
        scale_flag = SCALE_MIXED
    else:
        scale_flag = SCALE_CONSISTENT

    n_covered = int(turnover.notna().sum())
    return {
        "snap_date": snap.date(),
        "n_members": len(member_symbols),
        "n_covered": n_covered,
        "coverage": n_covered / len(member_symbols) if member_symbols else 0.0,
        "n_akshare": counts["akshare"],
        "n_baostock": counts["baostock"],
        "n_other_source": int((buckets == "other").sum()),
        "median_turnover_akshare": ak,
        "median_turnover_baostock": bs,
        "turnover_scale_flag": scale_flag,
    }


def derive_float_cap_weights(
    bars: pd.DataFrame,
    members: pd.DataFrame,
    *,
    lookback_days: int = WEIGHT_LOOKBACK_DAYS,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """逐期成分快照的流通市值权重（快照内归一化）与体检表。

    `bars` 需要原始口径长表的 `date/symbol/amount/turnover_rate` 列；带 `source` 时顺带
    产出分源换手率量级。取不到市值代理的成分不进权重表，只进体检表。
    """
    required = {"date", "symbol", "amount", "turnover_rate"}
    if bars is None or bars.empty or members is None or members.empty:
        return _empty(WEIGHT_COLUMNS), _empty(AUDIT_COLUMNS)
    missing = required - set(bars.columns)
    if missing:
        raise ValueError(f"bars 缺少列 {sorted(missing)}")
    if not {"snap_date", "symbol"}.issubset(members.columns):
        raise ValueError("members 需要 snap_date 与 symbol 列")

    keep = sorted(required | ({"source"} & set(bars.columns)))
    frame = bars.loc[:, keep].copy()
    frame["date"] = pd.to_datetime(frame["date"])
    frame["symbol"] = frame["symbol"].astype(str)
    frame["src"] = frame["source"].map(_source_bucket) if "source" in frame.columns else "other"
    frame["turnover_rate"] = numeric_series(frame["turnover_rate"])
    frame["mv"] = numeric_series(frame["amount"]) / frame["turnover_rate"]
    frame = frame[frame["mv"].notna() & (frame["mv"] > 0)]

    weight_rows: list[dict[str, Any]] = []
    audit_rows: list[dict[str, Any]] = []
    for snap, group in members.groupby("snap_date", sort=True):
        snap_ts = cast(pd.Timestamp, pd.Timestamp(cast(date, snap)))
        cutoff = snap_ts.normalize() - pd.to_timedelta(lookback_days, unit="D")
        member_symbols = sorted(set(group["symbol"].astype(str)))
        window = frame[(frame["date"] <= snap_ts) & (frame["date"] >= cutoff)]
        last = window.sort_values("date").groupby("symbol", as_index=False).tail(1)
        audit_rows.append(_snapshot_audit(snap_ts, member_symbols, last))
        if last.empty:
            continue
        cap = last.set_index("symbol")["mv"].reindex(member_symbols).dropna()
        if cap.empty or float(cap.sum()) <= 0:
            continue
        normalized = cap / float(cap.sum())
        weight_rows.extend(
            {"snap_date": snap_ts.date(), "symbol": symbol, "weight": float(weight)}
            for symbol, weight in normalized.items()
        )

    audit = pd.DataFrame(audit_rows, columns=pd.Index(AUDIT_COLUMNS))
    if not weight_rows:
        return _empty(WEIGHT_COLUMNS), audit
    return pd.DataFrame(weight_rows, columns=pd.Index(WEIGHT_COLUMNS)), audit


def mixed_unit_snapshots(audit: pd.DataFrame) -> int:
    """体检表里判定为跨源量纲不一致的快照数（>0 时派生权重不可用于对照实验）。"""
    if audit.empty:
        return 0
    return int((audit["turnover_scale_flag"] == SCALE_MIXED).sum())
