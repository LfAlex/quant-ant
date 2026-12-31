"""增量日线同步：单票与全市场并行共用同一套双源编排 + upsert 逻辑。

并行路径每 worker 独立持有 SourceOrchestrator：baostock 登录态按进程隔离，
切换日志写各自的 pid 子目录，避免多进程追加写竞争。
"""

from __future__ import annotations

import contextlib
import multiprocessing as mp
import os
import time
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from quant.core.logger import logger
from quant.data.ingestion.orchestrator import NoDailyDataError, SourceOrchestrator
from quant.data.store import read_daily, read_daily_range, store_daily

OVERLAP_DAYS = 7

_worker_orchestrator: SourceOrchestrator | None = None
_worker_data_dir = Path("data")


def _init_worker(data_dir: str, log_dir: str) -> None:
    """Worker 初始化：独立适配器 + 独立切换日志目录。"""
    global _worker_data_dir, _worker_orchestrator
    _worker_orchestrator = SourceOrchestrator(log_dir=Path(log_dir) / f"switches-pid{os.getpid()}")
    _worker_data_dir = Path(data_dir)


def _sync_classified(
    symbol: str,
    start: date,
    end: date,
    data_dir: Path,
    orchestrator: SourceOrchestrator,
    expected_days: set[date] | None = None,
) -> tuple[str, int, str]:
    """同步单票并分类：ok / up-to-date / empty / error。"""
    try:
        if expected_days is not None:
            return sync_symbol_exact(orchestrator, data_dir, symbol, start, end, expected_days)
        existing = read_daily(data_dir, symbol)
        up_to_date = (
            existing is not None
            and not existing.empty
            and max(start, existing["date"].max()) >= end
        )
        written = sync_symbol(orchestrator, data_dir, symbol, start, end)
        if written == 0:
            return symbol, 0, "up-to-date" if up_to_date else "empty"
        return symbol, written, "ok"
    except Exception as exc:  # noqa: BLE001 - 单票失败不能带走全市场
        return symbol, 0, f"error: {type(exc).__name__}: {exc}"


def _pool_sync(args: tuple[str, date, date, str, set[date] | None]) -> tuple[str, int, str]:
    symbol, start, end, data_dir_str, expected_days = args
    if _worker_orchestrator is None:
        raise RuntimeError("worker 未初始化：SourceOrchestrator 缺失")
    return _sync_classified(
        symbol, start, end, Path(data_dir_str), _worker_orchestrator, expected_days
    )


@dataclass
class SyncSummary:
    """一批标的的同步结果。"""

    written: int = 0
    ok: int = 0
    up_to_date: int = 0
    empty: int = 0
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def attempted(self) -> int:
        return self.ok + self.up_to_date + self.empty + len(self.failures)

    def status_text(self) -> str:
        return (
            f"成功 {self.ok} / 已最新 {self.up_to_date} / 空数据 {self.empty} / "
            f"失败 {len(self.failures)}（落库 {self.written} 行）"
        )

    def consume(self, symbol: str, written: int, status: str) -> None:
        if status == "ok":
            self.ok += 1
            self.written += written
        elif status == "up-to-date":
            self.up_to_date += 1
        elif status == "empty":
            self.empty += 1
        else:
            self.failures[symbol] = status


def sync_symbols_parallel(
    data_dir: Path,
    symbols: Sequence[str],
    start: date,
    end: date,
    *,
    workers: int = 1,
    log_dir: Path = Path("logs"),
    orchestrator: SourceOrchestrator | None = None,
    progress_every: int = 1000,
    on_progress: Callable[[int, int, SyncSummary], None] | None = None,
    expected_by_symbol: Mapping[str, set[date]] | None = None,
) -> SyncSummary:
    """同步一批标的；传入预期交易日后只回补缺口，workers > 1 时复用进程池。

    注入的 orchestrator 供串行路径测试使用，本批结束后会被关闭。
    """
    summary = SyncSummary()
    total = len(symbols)
    if on_progress is not None:
        on_progress(0, total, summary)
    if workers <= 1 or total <= 1:
        orch = orchestrator or SourceOrchestrator(log_dir=log_dir)
        try:
            for index, symbol in enumerate(symbols, start=1):
                expected_days = (
                    expected_by_symbol.get(symbol, set())
                    if expected_by_symbol is not None
                    else None
                )
                item = _sync_classified(symbol, start, end, data_dir, orch, expected_days)
                summary.consume(*item)
                if item[2].startswith("error"):
                    logger.error("{} 日线同步失败：{}", item[0], item[2])
                if progress_every and index % progress_every == 0:
                    logger.info("  日线同步进度 {}/{}", index, total)
                if on_progress is not None and (
                    index == total or (progress_every and index % progress_every == 0)
                ):
                    on_progress(index, total, summary)
        finally:
            orch.close()
        return summary

    tasks = [
        (
            symbol,
            start,
            end,
            str(data_dir),
            expected_by_symbol.get(symbol, set()) if expected_by_symbol is not None else None,
        )
        for symbol in symbols
    ]
    ctx = mp.get_context("spawn")
    with ctx.Pool(
        processes=workers,
        initializer=_init_worker,
        initargs=(str(data_dir), str(log_dir)),
    ) as pool:
        for index, item in enumerate(pool.imap_unordered(_pool_sync, tasks), start=1):
            summary.consume(*item)
            if item[2].startswith("error"):
                logger.error("{} 日线同步失败：{}", item[0], item[2])
            if progress_every and index % progress_every == 0:
                logger.info("  日线同步进度 {}/{}", index, total)
            if on_progress is not None and (
                index == total or (progress_every and index % progress_every == 0)
            ):
                on_progress(index, total, summary)
    return summary


def _read_covered_days(
    data_dir: Path,
    symbol: str,
    start: date,
    end: date,
) -> set[date]:
    existing = read_daily_range(data_dir, symbol, start, end)
    if existing is None or existing.empty:
        return set()
    return set(pd.to_datetime(existing["date"], errors="coerce").dt.date)


_QUOTE_URL = "https://qt.gtimg.cn/q="
_QUOTE_TIMEOUT_SECONDS = 6.0
# 停复牌公告按自然日缓存：同一批同步里多只股票共用同一份公告表。
_suspend_feed_cache: dict[date, list[tuple[str, date, date | None]]] = {}


def _tencent_quote_code(symbol: str) -> str | None:
    code, _, market = symbol.partition(".")
    if not code or market not in {"SH", "SZ", "BJ"}:
        return None
    return f"{market.lower()}{code}"


def _quote_suspended(symbol: str) -> bool:
    """腾讯快照行情状态位为 S（停牌）时返回 True。

    仅用于本地日线没有 tradestatus 的标的（如北交所只有新浪单源）。
    任何异常都按“未知”返回 False，保持原有失败归类，不吞掉真实缺口。
    """
    quote_code = _tencent_quote_code(symbol)
    if quote_code is None:
        return False
    request = urllib.request.Request(
        f"{_QUOTE_URL}{quote_code}", headers={"User-Agent": "Mozilla/5.0"}
    )
    try:
        with urllib.request.urlopen(request, timeout=_QUOTE_TIMEOUT_SECONDS) as response:
            text = response.read().decode("gbk", errors="replace")
    except Exception:  # noqa: BLE001 - 探测失败不改变原有失败判定
        return False
    if '="' not in text:
        return False
    fields = text.split('="', 1)[1].rsplit('"', 1)[0].split("~")
    return len(fields) > 40 and fields[40].strip().upper() == "S"


def _suspend_records(day: date) -> list[tuple[str, date, date | None]]:
    """百度股市通停复牌公告（按公告日期取当日全市场）。失败不缓存，按未知处理。"""
    if day in _suspend_feed_cache:
        return _suspend_feed_cache[day]
    import akshare as ak

    try:
        frame = ak.news_trade_notify_suspend_baidu(date=day.strftime("%Y%m%d"))
    except Exception:  # noqa: BLE001 - 公告源不可用时不改变失败判定
        return []
    records: list[tuple[str, date, date | None]] = []
    if frame is not None and not frame.empty:
        for _, row in frame.iterrows():
            code = str(row.get("股票代码", "")).split(".")[0].strip()
            if not code or code.lower() == "nan":
                continue
            start = pd.to_datetime(row.get("停牌时间"), errors="coerce")
            if pd.isna(start):
                continue
            end = pd.to_datetime(row.get("复牌时间"), errors="coerce")
            records.append((code.zfill(6), start.date(), None if pd.isna(end) else end.date()))
    _suspend_feed_cache[day] = records
    return records


def _suspended_by_announcement(symbol: str, missing: set[date]) -> bool:
    """缺失日是否全部落在停复牌公告的停牌区间内。

    公告按公告日抓取后合并匹配，覆盖内部缺口（复牌后补不回停牌日）
    以及跨多个交易日的停牌；任一日无法确认即返回 False。
    """
    if not missing:
        return False
    code = symbol.partition(".")[0].zfill(6)
    records = [record for day in missing for record in _suspend_records(day)]
    matched = {
        day
        for day in missing
        if any(
            record_code == code and start <= day and (end is None or day < end)
            for record_code, start, end in records
        )
    }
    return matched == missing


def _halted_without_bar(data_dir: Path, symbol: str, missing: set[date]) -> bool:
    """缺失日是否属于停牌无成交的交易日。

    停牌股在停牌期间没有成交，双源都取不到当日 K 线属于正常现象，
    应归类为空数据而不是同步失败。判定优先级：
    1. 本地日线 tradestatus=0 且缺失日全部在其之后（baostock 会写停牌行）；
    2. 缺失日全部命中停复牌公告（覆盖内部缺口，如复牌后永远补不回的停牌日）；
    3. 无 tradestatus 时，尾部缺口且快照行情停牌。
    """
    try:
        existing = read_daily(data_dir, symbol)
    except Exception:  # noqa: BLE001 - 状态探测失败不能额外吞掉原失败
        return False
    if existing is None or existing.empty:
        return False
    latest = existing.sort_values("date").iloc[-1]
    last_day = pd.to_datetime(latest["date"], errors="coerce")
    if pd.isna(last_day):
        return False
    tail_only = all(day > last_day.date() for day in missing)
    status: float | None = None
    if "tradestatus" in existing.columns:
        parsed = pd.to_numeric(
            pd.Series([latest["tradestatus"]], dtype=object), errors="coerce"
        ).iloc[0]
        status = None if pd.isna(parsed) else int(parsed)
    if tail_only and status == 0:
        return True
    if _suspended_by_announcement(symbol, missing):
        return True
    if tail_only and status is None:
        return _quote_suspended(symbol)
    return False


def _exact_details(
    start: date,
    end: date,
    expected_days: set[date],
    missing: set[date],
    written: int,
    remaining: set[date],
) -> dict[str, int | str]:
    return {
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "expected_days": len(expected_days),
        "missing_days": len(missing),
        "written": written,
        "remaining_days": len(remaining),
    }


def _missing_day_segments(expected_days: set[date], missing: set[date]) -> list[set[date]]:
    """把缺口按相邻开市日分组，一次请求只覆盖同一连续缺失段。"""
    segments: list[set[date]] = []
    current: set[date] = set()
    for day in sorted(expected_days):
        if day in missing:
            current.add(day)
        elif current:
            segments.append(current)
            current = set()
    if current:
        segments.append(current)
    return segments


def _fill_head_metrics_from_local(frame: pd.DataFrame, data_dir: Path, symbol: str) -> pd.DataFrame:
    """用本地前收补算回补区间首日的涨跌额/涨跌幅/振幅。

    停牌复牌日常见：回补请求虽多取了一个交易日，但该股当日停牌没有 K 线，
    适配器拿到的是区间首行，``close.shift(1)`` 为空而被置 0。此时应以本地
    停牌行（沿用停牌前收盘价）作为前收。
    """
    if frame.empty:
        return frame
    frame = frame.sort_values("date").reset_index(drop=True)
    first = frame.iloc[0]
    current_change = pd.to_numeric(pd.Series([first.get("change")]), errors="coerce").iloc[0]
    if pd.notna(current_change) and current_change != 0:
        return frame
    try:
        existing = read_daily(data_dir, symbol)
    except Exception:  # noqa: BLE001 - 本地读失败时保留适配器原值
        return frame
    if existing is None or existing.empty:
        return frame
    days = pd.to_datetime(existing["date"], errors="coerce").dt.date
    prior = existing.loc[days < first["date"]].sort_values("date")
    if prior.empty:
        return frame
    prev_close = pd.to_numeric(pd.Series([prior.iloc[-1]["close"]]), errors="coerce").iloc[0]
    if pd.isna(prev_close) or prev_close <= 0:
        return frame
    close = pd.to_numeric(pd.Series([first.get("close")]), errors="coerce").iloc[0]
    if pd.isna(close):
        return frame
    frame.loc[0, "change"] = round(float(close) - prev_close, 2)
    frame.loc[0, "pct_change"] = round((float(close) - prev_close) / prev_close * 100, 2)
    if {"high", "low"} <= set(frame.columns):
        frame.loc[0, "amplitude"] = round(
            (float(first["high"]) - float(first["low"])) / prev_close * 100, 2
        )
    return frame


def _sync_missing_days(
    orchestrator: SourceOrchestrator,
    data_dir: Path,
    symbol: str,
    start: date,
    end: date,
    expected_days: set[date],
    missing: set[date] | None = None,
) -> int:
    """只抓取缺失开市日；分散缺口分段请求，合并后仅写一次 Parquet。"""
    if missing is None:
        missing = expected_days - _read_covered_days(data_dir, symbol, start, end)
    frames: list[pd.DataFrame] = []
    sources: set[str] = set()
    known_days: set[date] | None = None
    for segment in _missing_day_segments(expected_days, missing):
        segment_start, segment_end = min(segment), max(segment)
        # 多取一个前置交易日，让适配器的 close.shift(1) 能算出首日涨幅/振幅；
        # 日终任务的 expected_days 可能只有当天，此时要从本地历史找前收。
        # 前置日不在 segment 内，后续 selected 会过滤掉，不会写库。
        prior_days = {day for day in expected_days if day < segment_start}
        if not prior_days and known_days is None:
            existing = read_daily(data_dir, symbol)
            known_days = (
                set(pd.to_datetime(existing["date"], errors="coerce").dt.date)
                if existing is not None and not existing.empty
                else set()
            )
            prior_days = {day for day in known_days if day < segment_start}
        fetch_start = max(prior_days) if prior_days else segment_start
        frame, source = orchestrator.fetch_daily(
            symbol, fetch_start, segment_end, expected_days=segment
        )
        if frame.empty:
            continue
        dates = pd.to_datetime(frame["date"], errors="coerce").dt.date
        selected = frame.loc[dates.isin(segment)]
        if not selected.empty:
            frames.append(selected)
            sources.add(source)
    if not frames:
        return 0
    merged = pd.concat(frames, ignore_index=True)
    merged = _fill_head_metrics_from_local(merged, data_dir, symbol)
    total = store_daily(data_dir, symbol, merged)
    logger.info(
        "{} 缺口回补 {} 段/{} 个交易日，落库 {} 行，来源 {}",
        symbol,
        len(frames),
        len(missing),
        total,
        "+".join(sorted(sources)),
    )
    return total


def sync_symbol_exact(
    orchestrator: SourceOrchestrator,
    data_dir: Path,
    symbol: str,
    start: date,
    end: date,
    expected_days: set[date],
    details: dict[str, int | str] | None = None,
) -> tuple[str, int, str]:
    """按预期开市日检查单票；仅回补缺失日期并复核。"""
    missing = set(expected_days)
    remaining = set(expected_days)
    written = 0
    try:
        covered = _read_covered_days(data_dir, symbol, start, end)
        missing = expected_days - covered
        if missing:
            written = _sync_missing_days(
                orchestrator, data_dir, symbol, start, end, expected_days, missing
            )
            covered = _read_covered_days(data_dir, symbol, start, end)
        remaining = expected_days - covered
        logger.info(
            "{} 日线精确检查：窗口 {} ~ {}，预期 {}，缺口 {}，补拉 {} 行，剩余缺口 {}",
            symbol,
            start,
            end,
            len(expected_days),
            len(missing),
            written,
            len(remaining),
        )
        if details is not None:
            details.update(_exact_details(start, end, expected_days, missing, written, remaining))
        if remaining:
            days = ", ".join(day.isoformat() for day in sorted(remaining))
            if _halted_without_bar(data_dir, symbol, remaining):
                logger.info("{} 停牌无成交，缺失交易日按空数据跳过：{}", symbol, days)
                return symbol, written, "empty"
            return symbol, written, f"error: 回补后仍缺失 {len(remaining)} 个交易日：{days}"
        return symbol, written, "ok" if missing else "up-to-date"
    except NoDailyDataError as exc:
        # 停牌或复牌当日 K 线未发布：记空数据，由后续任务按缺口重试。
        with contextlib.suppress(Exception):
            remaining = expected_days - _read_covered_days(data_dir, symbol, start, end)
        if details is not None:
            details.update(_exact_details(start, end, expected_days, missing, written, remaining))
        logger.warning("{} 各源暂无日线，按空数据跳过：{}", symbol, exc)
        return symbol, written, "empty"
    except Exception as exc:  # noqa: BLE001 - 单票失败不能阻断其它工作单元
        with contextlib.suppress(Exception):  # 读不到本地数据时沿用异常前口径
            remaining = expected_days - _read_covered_days(data_dir, symbol, start, end)
        if details is not None:
            details.update(_exact_details(start, end, expected_days, missing, written, remaining))
        logger.error(
            "{} 日线精确检查失败：窗口 {} ~ {}，预期 {}，缺口 {}，补拉 {} 行，剩余缺口 {}，{}: {}",
            symbol,
            start,
            end,
            len(expected_days),
            len(missing),
            written,
            len(remaining),
            type(exc).__name__,
            exc,
        )
        if remaining and _halted_without_bar(data_dir, symbol, remaining):
            logger.info("{} 停牌无成交，缺口回补失败按空数据跳过", symbol)
            return symbol, written, "empty"
        return symbol, 0, f"error: {type(exc).__name__}: {exc}"


class ExactSyncCancelled(Exception):
    """任务取消时停止派发并回收精确同步子进程。"""


@dataclass
class _ExactJob:
    symbol: str
    start: date
    end: date
    expected_days: set[date]
    missing: set[date]
    slot: int
    process: mp.Process
    connection: Any
    deadline: float


def _exact_fetch_worker(
    data_dir: str,
    log_dir: str,
    symbol: str,
    start: date,
    end: date,
    expected_days: set[date],
    connection: Any,
    *,
    orchestrator: SourceOrchestrator | None = None,
    close_connection: bool = True,
) -> None:
    owns_orchestrator = orchestrator is None
    orchestrator = orchestrator or SourceOrchestrator(
        log_dir=Path(log_dir) / f"switches-pid{os.getpid()}"
    )
    payload: tuple[str, int, str | None]
    try:
        written = _sync_missing_days(
            orchestrator, Path(data_dir), symbol, start, end, expected_days
        )
        payload = ("ok", written, None)
    except NoDailyDataError as exc:
        # 各源确认无当日 K 线（停牌/复牌未发布），按空数据回传而非失败。
        payload = ("empty", 0, str(exc))
    except Exception as exc:  # noqa: BLE001 - 把单票双源失败回传父进程
        payload = ("error", 0, f"{type(exc).__name__}: {exc}")
    finally:
        if owns_orchestrator:
            orchestrator.close()
    try:
        connection.send(payload)
    finally:
        if close_connection:
            connection.close()


@dataclass
class _ExactWorker:
    process: mp.Process
    connection: Any


def _exact_persistent_worker(
    data_dir: str,
    log_dir: str,
    connection: Any,
    worker_target: Callable[..., None],
) -> None:
    """长期存活的单槽 worker；单票异常回传后继续，硬卡死由父进程替换。"""
    orchestrator = SourceOrchestrator(log_dir=Path(log_dir) / f"switches-pid{os.getpid()}")
    try:
        while True:
            try:
                job = connection.recv()
            except EOFError:
                break
            if job is None:
                break
            symbol, start, end, expected_days = job
            worker_target(
                data_dir,
                log_dir,
                symbol,
                start,
                end,
                expected_days,
                connection,
                orchestrator=orchestrator,
                close_connection=False,
            )
    finally:
        orchestrator.close()
        connection.close()


def _start_exact_worker(
    ctx: Any,
    data_dir: Path,
    log_dir: Path,
    slot: int,
    worker_target: Callable[..., None],
) -> _ExactWorker:
    parent_connection, child_connection = ctx.Pipe(duplex=True)
    process = ctx.Process(
        target=_exact_persistent_worker,
        args=(str(data_dir), str(log_dir), child_connection, worker_target),
        name=f"daily-exact-worker-{slot}",
        daemon=True,
    )
    try:
        process.start()
    except Exception:
        parent_connection.close()
        child_connection.close()
        raise
    child_connection.close()
    return _ExactWorker(process=process, connection=parent_connection)


def _stop_exact_worker(worker: _ExactWorker, *, graceful: bool = False) -> None:
    if graceful and worker.process.is_alive():
        try:
            worker.connection.send(None)
            worker.process.join(timeout=2)
        except (BrokenPipeError, EOFError, OSError, ValueError):
            pass
    if worker.process.is_alive():
        worker.process.terminate()
        worker.process.join(timeout=1)
    if worker.process.is_alive():
        worker.process.kill()
        worker.process.join(timeout=1)
    worker.connection.close()


def _finish_exact_job(
    data_dir: Path,
    job: _ExactJob,
    outcome: str,
    written: int,
    error: str | None,
) -> tuple[tuple[str, int, str], dict[str, int | str]]:
    try:
        covered = _read_covered_days(data_dir, job.symbol, job.start, job.end)
        remaining = job.expected_days - covered
    except Exception as exc:  # noqa: BLE001 - 本地复核失败只归类当前票
        remaining = job.missing
        outcome, written = "error", 0
        error = f"{type(exc).__name__}: {exc}"
    details = _exact_details(job.start, job.end, job.expected_days, job.missing, written, remaining)
    if remaining and _halted_without_bar(data_dir, job.symbol, remaining):
        days = ", ".join(day.isoformat() for day in sorted(remaining))
        logger.info("{} 停牌无成交，缺失交易日按空数据跳过：{}", job.symbol, days)
        return (job.symbol, written, "empty"), details
    if outcome == "error":
        return (job.symbol, written, f"error: {error}"), details
    if outcome == "empty" and remaining:
        return (job.symbol, written, "empty"), details
    if remaining:
        days = ", ".join(day.isoformat() for day in sorted(remaining))
        status = f"error: 回补后仍缺失 {len(remaining)} 个交易日：{days}"
        return (job.symbol, written, status), details
    return (job.symbol, written, "ok"), details


def iter_symbols_exact_parallel(
    data_dir: Path,
    symbols: Sequence[str],
    start: date,
    end: date,
    expected_by_symbol: Mapping[str, set[date]],
    *,
    end_by_symbol: Mapping[str, date] | None = None,
    workers: int = 2,
    symbol_timeout_seconds: int = 120,
    log_dir: Path = Path("logs"),
    should_cancel: Callable[[], bool] | None = None,
    on_start: Callable[[str], None] | None = None,
    _worker_target: Callable[..., None] | None = None,
) -> Iterator[tuple[tuple[str, int, str], dict[str, int | str]]]:
    """有界执行精确补偿；缺口票复用可硬终止、可替换的持久 spawn worker。"""
    if workers < 1 or workers > 4:
        raise ValueError("workers 必须在 1～4 之间")
    if symbol_timeout_seconds <= 0:
        raise ValueError("symbol_timeout_seconds 必须大于 0")
    active: dict[str, _ExactJob] = {}
    worker_pool: list[_ExactWorker | None] = [None] * workers
    ctx = mp.get_context("spawn")
    symbol_list = list(symbols)
    next_index = 0
    completed = False

    def cancelled() -> bool:
        return should_cancel is not None and should_cancel()

    try:
        while next_index < len(symbol_list) or active:
            if cancelled():
                raise ExactSyncCancelled
            while next_index < len(symbol_list) and len(active) < workers:
                symbol = symbol_list[next_index]
                next_index += 1
                if on_start is not None:
                    on_start(symbol)
                symbol_end = end_by_symbol.get(symbol, end) if end_by_symbol else end
                expected_days = set(expected_by_symbol[symbol])
                try:
                    covered = _read_covered_days(data_dir, symbol, start, symbol_end)
                except Exception as exc:  # noqa: BLE001 - 本地读取失败不阻断其它票
                    missing = set(expected_days)
                    details = _exact_details(start, symbol_end, expected_days, missing, 0, missing)
                    yield (symbol, 0, f"error: {type(exc).__name__}: {exc}"), details
                    continue
                missing = expected_days - covered
                if not missing:
                    details = _exact_details(start, symbol_end, expected_days, missing, 0, set())
                    yield (symbol, 0, "up-to-date"), details
                    continue

                active_slots = {job.slot for job in active.values()}
                slot = next(index for index in range(workers) if index not in active_slots)
                worker = worker_pool[slot]
                if worker is not None and not worker.process.is_alive():
                    _stop_exact_worker(worker)
                    worker_pool[slot] = None
                    worker = None
                if worker is None:
                    try:
                        worker = _start_exact_worker(
                            ctx, data_dir, log_dir, slot, _worker_target or _exact_fetch_worker
                        )
                        worker_pool[slot] = worker
                    except Exception as exc:  # noqa: BLE001 - 启动失败只归类当前票
                        details = _exact_details(
                            start, symbol_end, expected_days, missing, 0, missing
                        )
                        yield (symbol, 0, f"error: {type(exc).__name__}: {exc}"), details
                        continue
                try:
                    worker.connection.send((symbol, start, symbol_end, expected_days))
                except (BrokenPipeError, EOFError, OSError, ValueError) as exc:
                    _stop_exact_worker(worker)
                    worker_pool[slot] = None
                    details = _exact_details(start, symbol_end, expected_days, missing, 0, missing)
                    yield (symbol, 0, f"error: {type(exc).__name__}: {exc}"), details
                    continue
                active[symbol] = _ExactJob(
                    symbol=symbol,
                    start=start,
                    end=symbol_end,
                    expected_days=expected_days,
                    missing=missing,
                    slot=slot,
                    process=worker.process,
                    connection=worker.connection,
                    deadline=time.monotonic() + symbol_timeout_seconds,
                )

            if not active:
                continue
            progressed = False
            for symbol, job in list(active.items()):
                outcome = "ok"
                written = 0
                error = None
                finished = False
                broken = False
                if job.connection.poll():
                    try:
                        outcome, written, error = job.connection.recv()
                        broken = not job.process.is_alive()
                    except (EOFError, OSError, ValueError) as exc:
                        outcome = "error"
                        broken = True
                        if isinstance(exc, EOFError) and not job.process.is_alive():
                            error = (
                                f"RuntimeError: 抓取进程异常退出（exitcode={job.process.exitcode}）"
                            )
                        else:
                            error = f"{type(exc).__name__}: {exc}"
                    finished = True
                elif not job.process.is_alive():
                    broken = True
                    if job.connection.poll(0.05):
                        try:
                            outcome, written, error = job.connection.recv()
                        except (EOFError, OSError, ValueError) as exc:
                            outcome, error = "error", f"{type(exc).__name__}: {exc}"
                    else:
                        outcome = "error"
                        error = f"RuntimeError: 抓取进程异常退出（exitcode={job.process.exitcode}）"
                    finished = True
                elif time.monotonic() >= job.deadline:
                    outcome = "error"
                    error = f"TimeoutError: 单票抓取超过 {symbol_timeout_seconds} 秒"
                    finished = True
                    broken = True
                if not finished:
                    continue
                if broken:
                    worker = worker_pool[job.slot]
                    if worker is not None:
                        _stop_exact_worker(worker)
                        worker_pool[job.slot] = None
                del active[symbol]
                progressed = True
                yield _finish_exact_job(data_dir, job, outcome, int(written), error)
            if active and not progressed:
                time.sleep(0.05)
        completed = True
    finally:
        for worker in worker_pool:
            if worker is not None:
                _stop_exact_worker(worker, graceful=completed)


def sync_symbol(
    orchestrator: SourceOrchestrator,
    data_dir: Path,
    symbol: str,
    start: date,
    end: date,
    *,
    overlap_days: int = OVERLAP_DAYS,
    force: bool = False,
    expected_days: set[date] | None = None,
) -> int:
    """增量拉取一只股票并落库；force 时绕过本地最大日期检查。"""
    existing = None if force else read_daily(data_dir, symbol)
    if existing is not None and not existing.empty:
        last = existing["date"].max()
        fetch_from = max(start, last - timedelta(days=overlap_days))
        if fetch_from >= end:
            return 0
    else:
        fetch_from = start
    if expected_days is None:
        df, source = orchestrator.fetch_daily(symbol, fetch_from, end)
    else:
        df, source = orchestrator.fetch_daily(symbol, fetch_from, end, expected_days=expected_days)
    if df.empty:
        return 0
    total = store_daily(data_dir, symbol, df)
    logger.info(
        "{} 落库 {} 行（{} ~ {}）来源 {}",
        symbol,
        total,
        df["date"].min(),
        df["date"].max(),
        source,
    )
    return total
