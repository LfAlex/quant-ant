"""复权价交叉校验核心：自算前复权 vs 官方前复权序列。

判定口径：两套独立实现的复权序列，**日收益率必须一致**。绝对价允许因基准日选择、
源端四舍五入产生常数级偏差，只上报不判定——因此「价格对不上但收益率对得上」是通过，
「收益率对不上」才说明事件缺失或因子算错。

除息日残差的判定规则（票 58 用第三独立源裁决 603259.SH 之后固化，别再让下一个人猜）：

1. 交易所口径的除权(息)参考价 `ref = (前收 − Σ现金红利 + Σ配股价×配股比) / (1 + Σ送转 + Σ配股比)`
   里，**现金红利是当日全部方案的合计**。所以一个除息日的加回额是「当日的总额」，
   一笔分红都不该丢；同源同日多笔方案在事件台账里合成一行总额（`quant/data/events.py`）。
2. 单日残差换算成每股缺口：`gap = raw_close × (对照前收/对照收 − 本地前收/本地收)`。
   `gap > 0` = 本地少加回。缺口 ≥ `ADD_BACK_TOL` 且该日本地已有事件 ⇒ **该除息日还有一笔
   分红没落库**（供应商分红表整笔漏记，只有它们的价格序列生效），不是 vendor 口径差异；
   该日本地无事件 ⇒ 事件缺失。两者都走补录/裁决，不放宽容差。
3. 只有「缺口小于 `ADD_BACK_TOL`」的单日残差才可能是真正的口径差异（源端复权基准、舍入），
   且仍需人工裁决——收益率残差从来不是可以自动忽略的噪声。

对照序列拿不到时返回 `unverified`，调用方必须以此否决验收，绝不返回「通过」。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast

import pandas as pd

from quant.core.numeric import numeric_series
from quant.data.adjust import AdjustmentEngine
from quant.data.store import read_daily

RET_TOL = 0.005  # 单日复权收益率差异阈值 0.5%
MIN_DAYS = 20  # 共同交易日少于该数不足以判定
LEVEL_REPORT_DAYS = 5  # 上报绝对价偏差最大的天数
DEFAULT_WINDOW_DAYS = 365
# 每股加回额缺口小于该值（0.5 分）才可能是源端舍入/基准日噪声；大于它就是少扣了一笔红利。
ADD_BACK_TOL = 0.005

STATUS_OK = "ok"
STATUS_MISMATCH = "mismatch"
STATUS_UNVERIFIED = "unverified"

CAUSE_PLAN_OMITTED = "该除息日还有一笔分红未落库（供应商分红表整笔漏记同日方案）"
CAUSE_EVENT_MISSING = "该除息日无事件记录（事件缺失，只有源的价格序列生效）"
CAUSE_LOCAL_OVERADD = "本地多加回（事件重复，或源已撤回该笔方案）"
CAUSE_NOISE = f"缺口 < {ADD_BACK_TOL} 元/股：口径级噪声，仍需人工确认后才算裁决完"


def diagnose_residual(
    *,
    local_prev: float,
    local_close: float,
    reference_prev: float,
    reference_close: float,
    raw_close: float,
    ledger_cash: float = 0.0,
) -> dict[str, Any]:
    """把一个除息日的收益率残差换算成「每股加回额缺口」并归因（票 58 的判定规则）。

    交易所参考价把当日**全部**现金红利一次从前收里扣掉，所以
    `D = raw_prev − raw_close × (qfq前收 / qfq收)`，两套序列的 D 之差就是缺口多少红利，
    与基准日选择无关（基准日只带来共同的乘性因子）。
    """
    if local_close <= 0 or reference_close <= 0 or raw_close <= 0:
        return {"gap_per_share": None, "cause": "价格非正，无法换算"}
    local_ratio = local_prev / local_close
    reference_ratio = reference_prev / reference_close
    gap = float(raw_close) * (local_ratio - reference_ratio)  # >0：本地少加回
    if abs(gap) < ADD_BACK_TOL:
        return {"gap_per_share": round(gap, 6), "cause": CAUSE_NOISE}
    if gap > 0:
        return {
            "gap_per_share": round(gap, 6),
            "cause": CAUSE_PLAN_OMITTED if ledger_cash > 0 else CAUSE_EVENT_MISSING,
            "ledger_cash": round(float(ledger_cash), 6),
            "expected_cash": round(float(ledger_cash) + gap, 6),
        }
    return {
        "gap_per_share": round(gap, 6),
        "cause": CAUSE_LOCAL_OVERADD,
        "ledger_cash": round(float(ledger_cash), 6),
    }


def to_close_series(df: pd.DataFrame, column: str) -> pd.Series:
    """取 date 索引的收盘价序列（正值、去重、升序）。"""
    if df is None or df.empty or column not in df.columns:
        return pd.Series(dtype="float64")
    frame = cast(pd.DataFrame, df[["date", column]]).copy()
    frame["date"] = pd.to_datetime(frame["date"]).dt.date
    values = numeric_series(frame[column])
    series = pd.Series(values.to_numpy(), index=frame["date"].to_numpy(), dtype="float64")
    series = cast(pd.Series, series.loc[series > 0])
    return cast(pd.Series, series.loc[~series.index.duplicated(keep="last")]).sort_index()


def local_qfq_series(
    symbol: str,
    start: date,
    end: date,
    *,
    data_dir: Path,
    engine: AdjustmentEngine,
) -> pd.Series:
    """本地原始价 + 事件表算出的前复权收盘序列。"""
    raw = read_daily(data_dir, symbol)
    if raw is None or raw.empty:
        return pd.Series(dtype="float64")
    window = cast(pd.DataFrame, raw[(raw["date"] >= start) & (raw["date"] <= end)])
    if window.empty:
        return pd.Series(dtype="float64")
    return to_close_series(engine.calculate_qfq(symbol, window.sort_values("date")), "qfq_close")


def reference_qfq_series(adapter: Any, symbol: str, start: date, end: date) -> pd.Series:
    """对照源官方前复权收盘序列（需 adapter.fetch_daily_adjusted）。"""
    return to_close_series(adapter.fetch_daily_adjusted(symbol, start, end, adjust="qfq"), "close")


def raw_close_series(symbol: str, start: date, end: date, *, data_dir: Path) -> pd.Series:
    """本地原始收盘序列（把残差换算成每股加回额要用未复权价）。"""
    raw = read_daily(data_dir, symbol)
    if raw is None or raw.empty:
        return pd.Series(dtype="float64")
    window = cast(pd.DataFrame, raw[(raw["date"] >= start) & (raw["date"] <= end)])
    return to_close_series(window, "close")


def ledger_cash_by_date(events: Sequence[Any]) -> dict[date, float]:
    """{除息日: 当日生效现金红利合计}——同日多笔方案求和，与交易所参考价口径一致。"""
    cash: dict[date, float] = {}
    for event in events:
        if event.event_type != "cash_div" or event.cash_per_share is None:
            continue
        cash[event.ex_date] = cash.get(event.ex_date, 0.0) + float(event.cash_per_share)
    return cash


def resolve_window(
    local_full: pd.Series,
    start: date | None,
    end: date | None,
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> tuple[date, date]:
    """未显式给区间时取本地最新交易日往前 window_days，保证两端基准日一致。"""
    if start and end:
        return start, end
    if local_full.empty:
        raise ValueError("无本地日线，无法确定校验区间")
    resolved_end = end or cast(date, max(local_full.index))
    resolved_start = start or resolved_end - timedelta(days=window_days)
    return resolved_start, resolved_end


def _diagnose_mismatch(
    day: Any,
    *,
    local: pd.Series,
    reference: pd.Series,
    local_ret: pd.Series,
    reference_ret: pd.Series,
    raw_closes: pd.Series | None,
    ledger_cash: dict[Any, float] | None,
) -> dict[str, Any] | None:
    """把一个超阈值交易日归因成「缺哪笔红利」；没有原始价可换算时返回 None。

    前一日的复权价从当日价与当日收益率反推（`prev = close / (1 + ret)`），基准日只贡献
    一个共同乘性因子，在两套序列的比值差里被约掉。
    """
    if raw_closes is None or day not in raw_closes.index:
        return None
    if local_ret.loc[day] <= -1.0 or reference_ret.loc[day] <= -1.0:
        return None
    return diagnose_residual(
        local_prev=float(local.loc[day]) / (1.0 + float(local_ret.loc[day])),
        local_close=float(local.loc[day]),
        reference_prev=float(reference.loc[day]) / (1.0 + float(reference_ret.loc[day])),
        reference_close=float(reference.loc[day]),
        raw_close=float(raw_closes.loc[day]),
        ledger_cash=float((ledger_cash or {}).get(day, 0.0)),
    )


def compare_qfq_series(
    local: pd.Series,
    reference: pd.Series,
    *,
    ret_tol: float = RET_TOL,
    min_days: int = MIN_DAYS,
    raw_closes: pd.Series | None = None,
    ledger_cash: dict[Any, float] | None = None,
) -> dict[str, Any]:
    """对比两套前复权序列，返回判定明细。

    status：ok（收益率一致）/ mismatch（有日收益率超阈值）/ unverified（样本不足）。

    给了 `raw_closes`（原始收盘，date 索引）与 `ledger_cash`（{除息日: 当日生效现金红利}）时，
    每个 mismatch 日附带 `diagnosis`：把残差换算成每股加回额缺口并归因，省得下一个人重算。
    """
    common = local.index.intersection(reference.index)
    result: dict[str, Any] = {
        "status": STATUS_UNVERIFIED,
        "n_common": int(len(common)),
        "max_ret_diff_pct": None,
        "max_level_diff_pct": None,
        "mismatches": [],
        "reason": None,
    }
    if len(common) < min_days:
        result["reason"] = f"共同交易日仅 {len(common)} 天（需 ≥{min_days}）"
        return result

    local_s = local.loc[common]
    ref_s = reference.loc[common]
    local_ret = local_s / local_s.shift(1) - 1.0
    ref_ret = ref_s / ref_s.shift(1) - 1.0
    ret_diff = (local_ret - ref_ret).abs().dropna()
    level_diff = ((local_s - ref_s) / ref_s).abs()

    if ret_diff.empty:
        result["reason"] = "无有效收益率可比"
        return result

    result["max_ret_diff_pct"] = round(float(ret_diff.max()) * 100, 4)
    result["max_level_diff_pct"] = round(float(level_diff.max()) * 100, 4)

    bad = ret_diff[ret_diff > ret_tol]
    for day, diff in bad.sort_values(ascending=False).head(LEVEL_REPORT_DAYS).items():
        item: dict[str, Any] = {
            "date": day.isoformat(),
            "local_qfq": round(float(local_s.loc[day]), 4),
            "reference_qfq": round(float(ref_s.loc[day]), 4),
            "local_ret_pct": round(float(local_ret.loc[day]) * 100, 4),
            "reference_ret_pct": round(float(ref_ret.loc[day]) * 100, 4),
            "ret_diff_pct": round(float(diff) * 100, 4),
        }
        diagnosis = _diagnose_mismatch(
            day,
            local=local_s,
            reference=ref_s,
            local_ret=local_ret,
            reference_ret=ref_ret,
            raw_closes=raw_closes,
            ledger_cash=ledger_cash,
        )
        if diagnosis is not None:
            item["diagnosis"] = diagnosis
        result["mismatches"].append(item)

    if result["mismatches"]:
        result["status"] = STATUS_MISMATCH
        result["reason"] = f"{len(bad)} 个交易日的复权收益率差异 > {ret_tol:.1%}"
    else:
        result["status"] = STATUS_OK
    return result
