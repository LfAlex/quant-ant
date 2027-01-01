"""换手率口径修复（票 56）：把混进日线 `turnover_rate` 的百分比值换算回小数。

两阶段，先离线后触网，因为它们的确定性完全不同：

**阶段 A（离线、可证）**：入库口径是 [0, 1] 的小数，所以库里 `>1` 的行按定义不可能
是小数、只可能是百分比口径直接写进来（错 100 倍）。原地 ÷100 是确定性修复，不需要外部锚。

**阶段 B（触网、外部锚）**：`≤1` 的百分比值（真实换手 0.96% 写成 0.96）落在合法区间内，
内部没有任何判据能发现——只有按主源重抓才能定口径。范围取阶段 A 之后仍然自相矛盾的块。

写回一律走 `store_daily`：它按 date 去重且后写覆盖先写，所以「读整分区→改→写回整分区」
不会重复追加，也不会绕过列序/分区规则。
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import cast

import pandas as pd

from quant.core.logger import logger
from quant.core.numeric import numeric_series
from quant.data.ingestion.daily_sync import SyncSummary
from quant.data.ingestion.orchestrator import SourceOrchestrator
from quant.data.store import store_daily
from quant.data.turnover_audit import FRACTION_CEILING, OUTLIER_RATIO

_refetch_orchestrator: SourceOrchestrator | None = None
_refetch_data_dir = Path("data")


def _init_refetch_worker(data_dir: str, log_dir: str) -> None:
    """阶段 B worker：独立登录态 + 独立切换日志目录，避免多进程追加写竞争。"""
    global _refetch_data_dir, _refetch_orchestrator
    _refetch_orchestrator = SourceOrchestrator(log_dir=Path(log_dir) / f"refetch-pid{os.getpid()}")
    _refetch_data_dir = Path(data_dir)


def _refetch_one(args: tuple[str, date, date]) -> tuple[str, int, str]:
    """阶段 B worker 入口：全区间重抓（绕开 sync_symbol 的增量短路）。"""
    symbol, start, end = args
    if _refetch_orchestrator is None:
        raise RuntimeError("worker 未初始化：SourceOrchestrator 缺失")
    return _refetch_symbol(_refetch_orchestrator, _refetch_data_dir, symbol, start, end)


@dataclass
class FractionRepairSummary:
    """阶段 A 的落点：改了多少行、在哪些文件。"""

    files: int = 0
    touched: int = 0
    rows: int = 0
    changes: list[dict] = field(default_factory=list)

    def status_text(self) -> str:
        return f"分区 {self.files} 个 / 改写 {self.touched} 个 / 换算 {self.rows:,} 行"


def repair_partition(frame: pd.DataFrame) -> tuple[pd.DataFrame, list[pd.DataFrame]]:
    """把一帧里 `>1` 的换手率 ÷100；返回新帧与「改前/改后」对照明细。

    明细只记 turnover_rate 一列，其余字段不动——修复不能顺带改价。
    """
    if "turnover_rate" not in frame.columns or frame.empty:
        return frame, []
    numeric = numeric_series(frame["turnover_rate"])
    mask = numeric > FRACTION_CEILING
    if not mask.any():
        return frame, []
    detail = pd.DataFrame(
        {
            "date": frame.loc[mask, "date"],
            "before": numeric[mask],
        }
    )
    out = frame.copy()
    out.loc[mask, "turnover_rate"] = numeric[mask] / 100.0
    detail["after"] = out.loc[mask, "turnover_rate"]
    return out, [detail]


def repair_fraction_ceiling(
    data_dir: Path,
    *,
    years: Iterable[int] | None = None,
    apply: bool = False,
    log_path: Path | None = None,
) -> FractionRepairSummary:
    """阶段 A：逐分区把越界行换算回小数。`apply=False` 时只统计不落盘。

    `--apply` 时把每一行的改前/改后写进 `log_path`：这是一次批量数据改写，
    留下逐行流水才能事后核对，也能按 before 反向还原。
    """
    wanted = set(years or ())
    root = Path(data_dir) / "daily"
    summary = FractionRepairSummary()
    handle = None
    if apply and log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = log_path.open("a", encoding="utf-8")
    try:
        for year_dir in sorted(root.glob("year=*")):
            year = int(year_dir.name.split("=")[1])
            if wanted and year not in wanted:
                continue
            for path in sorted(year_dir.glob("symbol=*.parquet")):
                symbol = path.stem.removeprefix("symbol=")
                summary.files += 1
                frame = pd.read_parquet(path)
                fixed, details = repair_partition(frame)
                if not details:
                    continue
                rows = sum(len(item) for item in details)
                summary.touched += 1
                summary.rows += rows
                summary.changes.append({"symbol": symbol, "year": year, "rows": rows})
                if not apply:
                    continue
                store_daily(Path(data_dir), symbol, fixed)
                if handle is not None:
                    for day, before, after in pd.concat(details)[
                        ["date", "before", "after"]
                    ].itertuples(index=False, name=None):
                        handle.write(
                            json.dumps(
                                {
                                    "symbol": symbol,
                                    "year": year,
                                    "date": str(day),
                                    "before": float(before),
                                    "after": float(after),
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
    finally:
        if handle is not None:
            handle.close()
    return summary


def refetch_symbols(
    data_dir: Path,
    ranges: Mapping[str, tuple[date, date]],
    *,
    workers: int = 4,
    log_dir: Path = Path("logs"),
    orchestrator: SourceOrchestrator | None = None,
) -> SyncSummary:
    """阶段 B：按「库里覆盖的日期区间」从主源重抓并 upsert。

    重抓范围必须是全区间——增量同步只重写最近 `OVERLAP_DAYS` 天，历史歪块碰不到。
    注入的 orchestrator 只走串行路径（测试用），本批结束会被关闭。
    """
    summary = SyncSummary()
    if not ranges:
        return summary
    tasks = [(symbol, start, end) for symbol, (start, end) in sorted(ranges.items())]
    if workers <= 1 or len(tasks) <= 1:
        orch = orchestrator or SourceOrchestrator(log_dir=log_dir / "refetch")
        try:
            for symbol, start, end in tasks:
                summary.consume(*_refetch_symbol(orch, data_dir, symbol, start, end))
        finally:
            orch.close()
        return summary

    ctx = mp.get_context("spawn")
    with ctx.Pool(
        processes=workers,
        initializer=_init_refetch_worker,
        initargs=(str(data_dir), str(log_dir)),
    ) as pool:
        for index, item in enumerate(pool.imap_unordered(_refetch_one, tasks), start=1):
            summary.consume(*item)
            if item[2].startswith("error"):
                logger.error("{} 重抓失败：{}", item[0], item[2])
            if index % 50 == 0:
                logger.info("  重抓进度 {}/{}", index, len(tasks))
    return summary


def _refetch_symbol(
    orchestrator: SourceOrchestrator,
    data_dir: Path,
    symbol: str,
    start: date,
    end: date,
) -> tuple[str, int, str]:
    try:
        frame, _source = orchestrator.fetch_daily(symbol, start, end)
        if frame.empty:
            return symbol, 0, "empty"
        return symbol, store_daily(Path(data_dir), symbol, frame), "ok"
    except Exception as exc:  # noqa: BLE001 - 单票失败不能带走整批
        return symbol, 0, f"error: {type(exc).__name__}: {exc}"


@dataclass
class UnitVerification:
    """单只标的「库内换手率 vs 主源换手率」的逐日对照结果。"""

    symbol: str
    rows_stored: int = 0
    rows_compared: int = 0
    rows_only_in_store: int = 0
    rows_uncomparable: int = 0
    rows_unit_break: int = 0
    rows_minor_diff: int = 0
    worst_ratio: float = 1.0
    breaks: list[dict] = field(default_factory=list)
    error: str = ""

    @property
    def verdict(self) -> str:
        if self.error:
            return "对照失败"
        if self.rows_unit_break:
            return "口径未修复"
        if self.rows_compared == 0:
            return "未验证"  # 主源给不出这个区间：不许算成干净
        return "与主源同口径"


def _stored_turnover(data_dir: Path, symbol: str) -> pd.DataFrame:
    """库里该标的的 (date, turnover_rate)，日期统一成 `datetime.date`。"""
    frames = []
    for path in sorted((Path(data_dir) / "daily").glob(f"*/symbol={symbol}.parquet")):
        frames.append(pd.read_parquet(path, columns=["date", "turnover_rate"]))
    if not frames:
        return pd.DataFrame(columns=pd.Index(["date", "turnover_rate"]))
    out = pd.concat(frames, ignore_index=True)
    out["date"] = pd.to_datetime(out["date"]).dt.date
    out["turnover_rate"] = numeric_series(out["turnover_rate"])
    return out.sort_values("date").reset_index(drop=True)


def verify_stored_units(
    data_dir: Path,
    symbol: str,
    *,
    fetch: Callable[[str, date, date], pd.DataFrame],
) -> UnitVerification:
    """与主源逐日对照，判「剩下的歪块是口径没修好，还是流通股本真的变过」。

    审计的反算判据只说得出「与该标的其余年份差 ≥30×」，说不出差的原因是单位还是市场。
    主源（新浪 `turnover` 原生小数）是独立锚：逐日一致 ⇒ 单位已对，歪块属股本结构变化；
    差 ≥30× ⇒ 单位仍未修好，得回到阶段 B。主源没有该区间时判「未验证」，不算通过。
    """
    result = UnitVerification(symbol=symbol)
    stored = _stored_turnover(Path(data_dir), symbol)
    result.rows_stored = len(stored)
    if stored.empty:
        return result
    start, end = stored["date"].min(), stored["date"].max()
    if not isinstance(start, date) or not isinstance(end, date):
        raise ValueError("换手率分区缺少有效日期")
    fetched = fetch(symbol, start, end)
    if fetched is None or fetched.empty:
        result.rows_only_in_store = len(stored)
        return result

    main = cast(pd.DataFrame, fetched[["date", "turnover_rate"]]).copy()
    main["date"] = pd.to_datetime(main["date"]).dt.date
    main["turnover_rate"] = numeric_series(main["turnover_rate"])
    merged = stored.merge(main, on="date", how="inner", suffixes=("_store", "_main"))
    result.rows_only_in_store = len(stored) - len(merged)

    both = merged.dropna(subset=["turnover_rate_store", "turnover_rate_main"])
    result.rows_uncomparable = len(merged) - len(both)
    for day, store_rate, main_rate in both[
        ["date", "turnover_rate_store", "turnover_rate_main"]
    ].itertuples(index=False, name=None):
        left, right = float(store_rate), float(main_rate)
        result.rows_compared += 1
        if left <= 0 or right <= 0:
            result.rows_minor_diff += 1  # 一边为 0：不是单位问题，单独不比对
            continue
        ratio = max(left, right) / min(left, right)
        result.worst_ratio = max(result.worst_ratio, ratio)
        if ratio >= OUTLIER_RATIO:
            result.rows_unit_break += 1
            if len(result.breaks) < 5:
                result.breaks.append(
                    {"date": str(day), "store": left, "main": right, "ratio": round(ratio, 2)}
                )
        elif abs(left - right) > 1e-9:
            result.rows_minor_diff += 1
    return result


def verify_symbols_units(
    data_dir: Path,
    symbols: Iterable[str],
    *,
    fetch: Callable[[str, date, date], pd.DataFrame] | None = None,
) -> list[UnitVerification]:
    """批量对照；默认锚是 AkShare 适配器（原生小数口径），只读不写。"""
    wanted = list(symbols)
    if not wanted:
        return []
    if fetch is None:
        from quant.data.ingestion.akshare_adapter import AkShareAdapter  # 触网依赖，延迟导入

        fetch = AkShareAdapter().fetch_daily

    results = []
    for index, symbol in enumerate(wanted, start=1):
        try:
            results.append(verify_stored_units(data_dir, symbol, fetch=fetch))
        except Exception as exc:  # noqa: BLE001 - 单票失败不能带走整批
            logger.error("{} 主源对照失败：{}", symbol, exc)
            results.append(UnitVerification(symbol=symbol, error=f"{type(exc).__name__}: {exc}"))
        if index % 10 == 0:
            logger.info("  对照进度 {}/{}", index, len(wanted))
    return results
