"""另类数据每夜刷新：两融/龙虎榜/涨停池/资金流/ETF 份额/事件/估值/财务/行业。

设计（票 30）：
- 每一项独立 try/except：单源失败计入 failures，不阻断主链路。
- 全市场级接口（资金流排行、两融、龙虎榜、涨停池）每日调用一次。
- 逐票接口（事件、估值、财务）按 ``symbol_limit`` 截断，默认 50 只/夜。
- 财务/行业按周刷新，用 marker 文件记录最近一周，避免每天重复全量抓取。
"""

from __future__ import annotations

import json
import multiprocessing as mp
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger
from quant.data.adjust import CorporateEvent
from quant.data.calendar import open_days
from quant.data.etf_share import EtfShareRecord, store_etf_shares
from quant.data.events import events_from_frame, store_events
from quant.data.financial import store_fetched_reports
from quant.data.fund_flow import (
    FUND_FLOW_CHANNEL,
    FundFlowRecord,
    clear_channel_cooldown,
    load_channel_cooldown,
    load_fund_flow_dates,
    records_from_frame,
    set_channel_cooldown,
    store_fund_flow,
)
from quant.data.industry import IndustryMapping, store_industry
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.ingestion.base import (
    FinancialReport as FetchedReport,
)
from quant.data.ingestion.base import (
    StalledFetch,
    fetch_budget,
)
from quant.data.limit_pool import LimitPoolRecord, fetch_limit_pool, store_limit_pool
from quant.data.margin import MarginDetail, fetch_margin_detail, store_margin
from quant.data.top_traders import TopTraderRecord, fetch_top_traders, store_top_traders
from quant.data.valuation import (
    DailyValuation,
    merge_valuation_sources,
    store_valuation,
)

_WEEKLY_INTERVAL_DAYS = 6

# 复盘任务靠 alt_data_coverage 跳过已采集的日期；这里的白名单必须与该表的
# CHECK 约束保持一致，写其他通道会直接被数据库拒绝。
ALT_COVERAGE_CHANNELS = frozenset({"limit_pool", "top_traders", "margin"})


@dataclass
class AltRefreshSettings:
    symbol_limit: int = 50
    event_lookback_days: int = 180
    valuation_lookback_days: int = 30
    fund_flow_backfill_days: int = 0
    financial_years: int = 2
    per_symbol_timeout: int = 60
    workers: int = 4
    max_consecutive_failures: int = 3
    fund_flow_abort_failures: int = 30
    fund_flow_cooldown_hours: int = 24
    weekly: bool = True
    marker_path: Path = Path("data/alt_refresh_marker.json")


@dataclass
class AltRefreshResult:
    refreshed: dict[str, int] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "refreshed": dict(self.refreshed),
            "failures": dict(self.failures),
            "skipped": list(self.skipped),
            "details": dict(self.details),
        }


class AltDataSource(Protocol):
    """另类数据源协议；测试注入替身，生产用 DefaultAltDataSource。"""

    def fund_flow(self, trade_date: date) -> list[FundFlowRecord]: ...

    def fund_flow_history(self, symbol: str, start: date, end: date) -> list[FundFlowRecord]: ...

    def limit_pool(self, trade_date: date) -> list[LimitPoolRecord]: ...

    def margin(self, trade_date: date) -> list[MarginDetail]: ...

    def top_traders(self, trade_date: date) -> list[TopTraderRecord]: ...

    def etf_share(self, trade_date: date) -> list[EtfShareRecord]: ...

    def events(self, symbol: str, start: date, end: date) -> list[CorporateEvent]: ...

    def valuation(self, symbol: str, start: date, end: date) -> list[DailyValuation]: ...

    def financials(self, symbol: str, start_year: int) -> tuple[list[FetchedReport], str]: ...

    def industry(self) -> list[IndustryMapping]: ...

    def close(self) -> None: ...


class DefaultAltDataSource:
    """真实数据源：AkShare 主源 + baostock 补源。"""

    def __init__(self) -> None:
        self.ak = AkShareAdapter()
        self.bs = BaostockAdapter()

    def fund_flow(self, trade_date: date) -> list[FundFlowRecord]:
        try:
            return records_from_frame(self.ak.fetch_fund_flow_rank(trade_date))
        except Exception as exc:  # noqa: BLE001 - 主源失败切数据中心快照
            logger.warning("资金流排行主源失败（{}），改用数据中心快照", exc)
        records = records_from_frame(self.ak.fetch_fund_flow_snapshot())
        matched = [record for record in records if record.trade_date == trade_date]
        if not matched:
            raise RuntimeError("东财数据中心快照不含当日资金流")
        return matched

    def fund_flow_history(self, symbol: str, start: date, end: date) -> list[FundFlowRecord]:
        return records_from_frame(self.ak.fetch_fund_flow_history(symbol, start, end))

    def fund_flow_snapshot(self) -> list[FundFlowRecord]:
        """备用源：东财数据中心当日全市场主力净流入快照。"""
        return records_from_frame(self.ak.fetch_fund_flow_snapshot())

    def limit_pool(self, trade_date: date) -> list[LimitPoolRecord]:
        return fetch_limit_pool(trade_date)

    def margin(self, trade_date: date) -> list[MarginDetail]:
        return fetch_margin_detail(trade_date)

    def top_traders(self, trade_date: date) -> list[TopTraderRecord]:
        return fetch_top_traders(trade_date)

    def etf_share(self, trade_date: date) -> list[EtfShareRecord]:
        return self.ak.fetch_etf_shares(trade_date)

    def events(self, symbol: str, start: date, end: date) -> list[CorporateEvent]:
        try:
            frame = self.ak.fetch_events(symbol, start, end)
        except Exception as exc:  # noqa: BLE001 - 主源失败切备源
            logger.warning("{} 事件主源失败（{}），切 baostock", symbol, exc)
            frame = pd.DataFrame()
        if frame.empty:
            frame = self.bs.fetch_events(symbol, start, end)
        return events_from_frame(frame)

    def valuation(self, symbol: str, start: date, end: date) -> list[DailyValuation]:
        empty = pd.DataFrame(columns=pd.Index(["trade_date", "pe_ttm", "pb"]))
        try:
            ak_df = self.ak.fetch_valuation(symbol, start, end)
        except Exception as exc:  # noqa: BLE001 - 主源失败切备源
            logger.warning("{} 估值主源失败（{}），切 baostock", symbol, exc)
            ak_df = empty
        bs_df = empty
        if ak_df.empty:
            try:
                bs_df = self.bs.fetch_valuation(symbol, start, end)
            except Exception as exc:  # noqa: BLE001
                logger.warning("{} 估值备源失败：{}", symbol, exc)
        return merge_valuation_sources(ak_df, bs_df, symbol)

    def financials(self, symbol: str, start_year: int) -> tuple[list[FetchedReport], str]:
        try:
            return self.bs.fetch_financials(symbol, start_year=start_year), "baostock"
        except Exception as exc:  # noqa: BLE001 - 精确公告日主源失败切备源
            logger.warning("{} 财务 baostock 失败（{}），切 AkShare", symbol, exc)
            return self.ak.fetch_financials(symbol, start_year=start_year), "akshare_est"

    def industry(self) -> list[IndustryMapping]:
        frame = self.ak.fetch_sw_industry()
        return [
            IndustryMapping(
                symbol=str(row["symbol"]),
                sw_code=str(row["sw_code"]),
                sw_name=str(row["sw_name"]),
                effective_date=row["effective_date"],
            )
            for _, row in frame.iterrows()
        ]

    def close(self) -> None:
        self.bs.logout()


class AltRefreshCancelled(Exception):
    """任务取消：停止继续派发抓取，并由调用方按取消语义处理。"""


@dataclass(frozen=True)
class _FundFlowJob:
    symbol: str
    start: date
    end: date
    missing_days: frozenset[date] | None = None


@dataclass
class _FundFlowWorker:
    process: Any
    connection: Any


@dataclass
class _ActiveFundFlowJob:
    job: _FundFlowJob
    slot: int
    deadline: float


def _run_fund_flow_job(data_source: AltDataSource, job: _FundFlowJob) -> list[FundFlowRecord]:
    return data_source.fund_flow_history(job.symbol, job.start, job.end)


def _fund_flow_persistent_worker(
    connection: Any,
    job_runner: Callable[[AltDataSource, _FundFlowJob], list[FundFlowRecord]],
) -> None:
    """单槽持久 worker；普通异常不退出，卡死由父进程终止并替换。"""
    data_source = DefaultAltDataSource()
    try:
        while True:
            try:
                job = connection.recv()
            except EOFError:
                break
            if job is None:
                break
            try:
                payload = job_runner(data_source, job)
                response = ("ok", payload, None)
            except Exception as exc:  # noqa: BLE001 - 回传单票数据源异常并复用 worker
                response = ("error", None, f"{type(exc).__name__}: {exc}")
            connection.send(response)
    finally:
        try:
            data_source.close()
        except Exception as exc:  # noqa: BLE001 - 进程退出时关闭失败不影响父进程
            logger.debug("资金流 worker 数据源关闭失败：{}", exc)
        connection.close()


def _start_fund_flow_worker(
    ctx: Any,
    slot: int,
    job_runner: Callable[[AltDataSource, _FundFlowJob], list[FundFlowRecord]],
) -> _FundFlowWorker:
    parent_connection, child_connection = ctx.Pipe(duplex=True)
    process = ctx.Process(
        target=_fund_flow_persistent_worker,
        args=(child_connection, job_runner),
        name=f"alt-fund-flow-worker-{slot}",
        daemon=True,
    )
    try:
        process.start()
    except Exception:
        parent_connection.close()
        child_connection.close()
        raise
    child_connection.close()
    return _FundFlowWorker(process=process, connection=parent_connection)


def _stop_fund_flow_worker(worker: _FundFlowWorker, *, graceful: bool = False) -> None:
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


def _check_alt_cancel(should_cancel: Callable[[], bool] | None) -> None:
    if should_cancel is not None and should_cancel():
        raise AltRefreshCancelled("另类数据刷新已取消")


def _iter_fund_flow_jobs(
    jobs: list[_FundFlowJob],
    *,
    workers: int,
    per_symbol_timeout: int,
    should_cancel: Callable[[], bool] | None = None,
    _job_runner: Callable[[AltDataSource, _FundFlowJob], list[FundFlowRecord]] | None = None,
) -> Iterator[tuple[_FundFlowJob, str, list[FundFlowRecord] | None, str | None]]:
    """有限并发执行资金流任务；正常复用 worker，异常退出/超时后替换。"""
    if workers < 1 or workers > 4:
        raise ValueError("workers 必须在 1～4 之间")
    ctx = mp.get_context("spawn")
    worker_pool: list[_FundFlowWorker | None] = [None] * workers
    active: dict[int, _ActiveFundFlowJob] = {}
    next_index = 0
    completed = False
    runner = _job_runner or _run_fund_flow_job
    try:
        while next_index < len(jobs) or active:
            _check_alt_cancel(should_cancel)
            while next_index < len(jobs) and len(active) < workers:
                job = jobs[next_index]
                next_index += 1
                active_slots = set(active)
                slot = next(index for index in range(workers) if index not in active_slots)
                worker = worker_pool[slot]
                if worker is not None and not worker.process.is_alive():
                    _stop_fund_flow_worker(worker)
                    worker_pool[slot] = None
                    worker = None
                if worker is None:
                    try:
                        worker = _start_fund_flow_worker(ctx, slot, runner)
                        worker_pool[slot] = worker
                    except Exception as exc:  # noqa: BLE001 - 启动失败只归类当前任务
                        yield job, "error", None, f"{type(exc).__name__}: {exc}"
                        continue
                try:
                    worker.connection.send(job)
                except (BrokenPipeError, EOFError, OSError, ValueError) as exc:
                    _stop_fund_flow_worker(worker)
                    worker_pool[slot] = None
                    yield job, "error", None, f"{type(exc).__name__}: {exc}"
                    continue
                timeout = (
                    time.monotonic() + per_symbol_timeout
                    if per_symbol_timeout > 0
                    else float("inf")
                )
                active[slot] = _ActiveFundFlowJob(job=job, slot=slot, deadline=timeout)

            if not active:
                continue
            progressed = False
            for slot, current in list(active.items()):
                worker = worker_pool[slot]
                if worker is None:
                    del active[slot]
                    continue
                outcome = "ok"
                payload = None
                error = None
                finished = False
                broken = False
                if worker.connection.poll():
                    try:
                        outcome, payload, error = worker.connection.recv()
                        broken = not worker.process.is_alive()
                    except (EOFError, OSError, ValueError) as exc:
                        outcome = "error"
                        broken = True
                        error = f"{type(exc).__name__}: {exc}"
                    finished = True
                elif not worker.process.is_alive():
                    broken = True
                    outcome = "error"
                    error = (
                        "RuntimeError: 资金流抓取进程异常退出"
                        f"（exitcode={worker.process.exitcode}）"
                    )
                    finished = True
                elif time.monotonic() >= current.deadline:
                    outcome = "error"
                    error = f"单标的抓取超过 {per_symbol_timeout}s 预算，判定连接卡死并跳过"
                    broken = True
                    finished = True
                if not finished:
                    continue
                if broken:
                    _stop_fund_flow_worker(worker)
                    worker_pool[slot] = None
                del active[slot]
                progressed = True
                yield current.job, outcome, payload, error
            if active and not progressed:
                time.sleep(0.05)
        completed = True
    finally:
        for worker in worker_pool:
            if worker is not None:
                _stop_fund_flow_worker(worker, graceful=completed)


def _fill_fund_flow_from_snapshot(
    conn: Connection,
    data_source: Any,
    jobs: list[_FundFlowJob],
    start: date,
    trade_date: date,
) -> tuple[int, date | None]:
    """用东财数据中心快照补齐最近交易日的主力净流入，返回（写入行数，快照日期）。

    历史接口（push2his）被拦截时，数据中心（datacenter-web）通常仍可用，
    口径一致：PRIME_INFLOW = 超大单 + 大单。只补缺口内的标的，不覆盖已有数据。
    """
    fetcher = getattr(data_source, "fund_flow_snapshot", None)
    if not callable(fetcher):
        return 0, None
    try:
        records = fetcher() or []
    except AltRefreshCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - 备用源失败只告警
        logger.warning("资金流数据中心快照不可用：{}", exc)
        return 0, None
    if not records:
        return 0, None
    snapshot_date = max(record.trade_date for record in records)
    if not start <= snapshot_date <= trade_date:
        return 0, snapshot_date
    pending = {
        job.symbol for job in jobs if job.missing_days is None or snapshot_date in job.missing_days
    }
    selected = [
        record
        for record in records
        if record.symbol in pending and record.trade_date == snapshot_date
    ]
    if not selected:
        return 0, snapshot_date
    try:
        return store_fund_flow(conn, selected), snapshot_date
    except AltRefreshCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - 快照入库失败只告警
        logger.warning("资金流数据中心快照入库失败：{}", exc)
        return 0, snapshot_date


def record_alt_coverage(conn: Connection, trade_date: date, channel: str, row_count: int) -> None:
    """记录某日某通道已成功采集，供复盘任务跳过重复抓取。

    只写白名单内的通道；写入失败不应影响该通道本次已提交的数据。
    """
    if channel not in ALT_COVERAGE_CHANNELS:
        return
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO alt_data_coverage (trade_date, channel, row_count) "
            "VALUES (%s, %s, %s) "
            "ON CONFLICT (trade_date, channel) DO UPDATE "
            "SET row_count = EXCLUDED.row_count, fetched_at = now()",
            (trade_date, channel, row_count),
        )
    conn.commit()


def refresh_alt_data(
    conn: Connection,
    trade_date: date,
    symbols: list[str],
    *,
    source: AltDataSource | None = None,
    settings: AltRefreshSettings | None = None,
    should_cancel: Callable[[], bool] | None = None,
    completed_channels: set[str] | None = None,
    on_work_item: Callable[[str, str, int | None, str | None], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> AltRefreshResult:
    """刷新当日另类数据；单项失败只记录，任务取消明确抛出。"""
    settings = settings or AltRefreshSettings()
    completed_channels = completed_channels or set()
    use_process_workers = source is None
    data_source = source or DefaultAltDataSource()
    result = AltRefreshResult()

    def run(name: str, fn) -> None:
        if name in completed_channels:
            result.skipped.append(name)
            if on_progress is not None:
                on_progress(f"另类数据 {name}：成功工作单元已跳过")
            return
        if on_work_item is not None:
            on_work_item(name, "running", None, None)
        if on_progress is not None:
            on_progress(f"另类数据 {name}：刷新中")
        try:
            written = int(fn())
        except AltRefreshCancelled:
            conn.rollback()
            if on_work_item is not None:
                on_work_item(name, "cancelled", None, "用户取消")
            raise
        except Exception as exc:  # noqa: BLE001 - 单源失败不阻断
            conn.rollback()
            error = f"{type(exc).__name__}: {exc}"
            result.failures[name] = error
            if on_work_item is not None:
                on_work_item(name, "failed", None, error)
            logger.warning("另类数据 {} 刷新失败：{}", name, exc)
            return
        # 先提交本通道，再记录成功工作项；崩溃重试不会跳过未落库的数据。
        conn.commit()
        result.refreshed[name] = written
        channel_failures = [
            key for key in result.failures if key == name or key.startswith(f"{name}:")
        ]
        error = result.failures.get(name) or (
            f"{len(channel_failures)} 个标的失败" if channel_failures else None
        )
        # 只有真正写入数据才算覆盖：0 行说明当日尚未发布或没取到，
        # 不能记覆盖，否则次日的复盘回补会永久跳过这一天。
        if error is None and written > 0:
            try:
                record_alt_coverage(conn, trade_date, name, written)
            except Exception as exc:  # noqa: BLE001 - 覆盖率写入失败不影响本通道
                conn.rollback()
                logger.warning("另类数据 {} 覆盖率写入失败：{}", name, exc)
        if on_work_item is not None:
            on_work_item(name, "failed" if error else "succeeded", written, error)
        if on_progress is not None:
            on_progress(f"另类数据 {name}：写入 {written} 行" + (f"，{error}" if error else ""))

    def record_fund_flow_failure(symbol: str, error: str) -> None:
        result.failures[f"fund_flow:{symbol}"] = error
        logger.warning("{} 资金流历史回补失败：{}", symbol, error)

    def direct_fund_flow_jobs(
        jobs: list[_FundFlowJob],
    ) -> Iterator[tuple[_FundFlowJob, str, list[FundFlowRecord] | None, str | None]]:
        """注入数据源保留串行替身路径；生产源走可硬终止的子进程。"""
        for job in jobs:
            _check_alt_cancel(should_cancel)
            try:
                with fetch_budget(settings.per_symbol_timeout):
                    records = data_source.fund_flow_history(job.symbol, job.start, job.end)
            except AltRefreshCancelled:
                raise
            except StalledFetch as exc:
                yield job, "error", None, str(exc)
            except Exception as exc:  # noqa: BLE001 - 单票失败不阻断全市场回补
                yield job, "error", None, f"{type(exc).__name__}: {exc}"
            else:
                yield job, "ok", records, None

    def refresh_fund_flow_history() -> int:
        start = trade_date - timedelta(days=settings.fund_flow_backfill_days)
        covered_by_symbol = load_fund_flow_dates(conn, start, trade_date, symbols)
        try:
            expected_days = open_days(conn, start, trade_date)
        except Exception as exc:  # noqa: BLE001 - 日历不可用时保守走旧完整回补
            logger.warning("交易日历不可用，资金流按完整窗口回补：{}", exc)
            expected_days = set()

        jobs: list[_FundFlowJob] = []
        if expected_days:
            for symbol in symbols:
                covered = covered_by_symbol.get(symbol, set())
                missing_days = expected_days - covered
                if not missing_days:
                    continue
                # 单票只需一次抓取即可返回整段历史，按标的合并缺口避免同票多段重复请求
                jobs.append(
                    _FundFlowJob(
                        symbol=symbol,
                        start=min(missing_days),
                        end=max(missing_days),
                        missing_days=frozenset(missing_days),
                    )
                )
        else:
            jobs = [_FundFlowJob(symbol, start, trade_date) for symbol in symbols]

        # 处于冷却期时不打历史接口，但仍用数据中心快照补齐最近一个交易日。
        if use_process_workers:
            cooldown_until: datetime | None = None
            try:
                cooldown_until = load_channel_cooldown(conn, FUND_FLOW_CHANNEL)
            except Exception as exc:  # noqa: BLE001 - 渠道状态不可用不阻断回补
                logger.warning("资金流渠道状态读取失败：{}", exc)
            if not isinstance(cooldown_until, datetime):
                cooldown_until = None
            elif cooldown_until.tzinfo is None:
                cooldown_until = cooldown_until.replace(tzinfo=UTC)
            if cooldown_until is not None and cooldown_until > datetime.now(UTC):
                snapshot_filled, snapshot_date = _fill_fund_flow_from_snapshot(
                    conn, data_source, jobs, start, trade_date
                )
                message = (
                    "资金流渠道冷却中（至 "
                    f"{cooldown_until.astimezone():%Y-%m-%d %H:%M}），本轮跳过历史回补"
                )
                if snapshot_filled:
                    message += f"；已用数据中心快照补齐 {snapshot_date}（{snapshot_filled} 行）"
                logger.warning(message)
                if on_progress is not None:
                    on_progress(message)
                result.details["fund_flow"] = {
                    "skipped_by_cooldown": True,
                    "cooldown_until": cooldown_until.isoformat(),
                    "snapshot_filled": snapshot_filled,
                    "snapshot_date": snapshot_date.isoformat() if snapshot_date else None,
                }
                result.failures["fund_flow"] = message
                return snapshot_filled

        def run_batch(
            batch: list[_FundFlowJob], workers: int
        ) -> Iterator[tuple[_FundFlowJob, str, list[FundFlowRecord] | None, str | None]]:
            if not use_process_workers:
                return direct_fund_flow_jobs(batch)
            return _iter_fund_flow_jobs(
                batch,
                workers=workers,
                per_symbol_timeout=settings.per_symbol_timeout,
                should_cancel=should_cancel,
            )

        written = 0
        consecutive_failures = 0
        failed_segments = 0
        empty_segments = 0
        processed = 0
        degraded = False
        aborted = False
        failed_symbols: set[str] = set()
        total = len(jobs)
        batch_size = 100
        if on_progress is not None:
            on_progress(f"资金流缺口回补 0/{total}")

        for batch_start in range(0, total, batch_size):
            batch = jobs[batch_start : batch_start + batch_size]
            workers = 1 if degraded else settings.workers
            for job, outcome, records, error in run_batch(batch, workers):
                _check_alt_cancel(should_cancel)
                processed += 1
                if outcome == "error":
                    consecutive_failures += 1
                    failed_segments += 1
                    failed_symbols.add(job.symbol)
                    record_fund_flow_failure(job.symbol, error or "未知资金流抓取错误")
                    if consecutive_failures >= settings.max_consecutive_failures and not degraded:
                        degraded = True
                        logger.warning(
                            "资金流数据源连续 {} 次异常，后续批次降为单 worker，"
                            "继续处理全部剩余缺口",
                            consecutive_failures,
                        )
                    if consecutive_failures >= settings.fund_flow_abort_failures:
                        aborted = True
                        break
                else:
                    # 空数据是正常结果，既清连续异常计数，也不写入 failures。
                    consecutive_failures = 0
                    empty_segments += int(not records)
                    selected_records = records or []
                    if job.missing_days is not None:
                        covered = covered_by_symbol.get(job.symbol, set())
                        selected_records = [
                            record
                            for record in selected_records
                            if record.trade_date in job.missing_days
                            and record.trade_date not in covered
                        ]
                    try:
                        written += store_fund_flow(conn, selected_records)
                    except AltRefreshCancelled:
                        raise
                    except Exception as exc:  # noqa: BLE001 - 保持单票入库失败隔离
                        failed_segments += 1
                        failed_symbols.add(job.symbol)
                        record_fund_flow_failure(job.symbol, f"{type(exc).__name__}: {exc}")

                if on_progress is not None and (processed % 100 == 0 or processed == total):
                    degraded_text = "，单 worker 降级" if degraded else ""
                    on_progress(
                        f"资金流缺口回补 {processed}/{total}：写入 {written} 行，"
                        f"失败 {failed_segments} 段{degraded_text}"
                    )

            if aborted:
                break

        remaining = total - processed
        snapshot_filled = 0
        snapshot_date: date | None = None
        if aborted:
            failed_segments += remaining
            logger.warning(
                "资金流历史接口连续 {} 段失败，判定不可用，尝试用数据中心快照补齐当日",
                consecutive_failures,
            )
            snapshot_filled, snapshot_date = _fill_fund_flow_from_snapshot(
                conn, data_source, jobs[processed:], start, trade_date
            )
            written += snapshot_filled

        details: dict[str, Any] = {
            "total_segments": total,
            "processed_segments": processed,
            "failed_segments": failed_segments,
            "empty_segments": empty_segments,
            "failed_symbols": len(failed_symbols),
            "degraded_to_single_worker": degraded,
            "rows_written": written,
            "aborted": aborted,
            "aborted_remaining_segments": remaining if aborted else 0,
            "snapshot_filled": snapshot_filled,
            "snapshot_date": snapshot_date.isoformat() if snapshot_date else None,
        }
        if expected_days:
            final_coverage = load_fund_flow_dates(conn, start, trade_date, symbols)
            expected_cells = len(symbols) * len(expected_days)
            covered_cells = sum(
                len(days.intersection(expected_days)) for days in final_coverage.values()
            )
            details.update(
                {
                    "expected_symbol_days": expected_cells,
                    "covered_symbol_days": covered_cells,
                    "coverage_pct": (
                        round(covered_cells * 100 / expected_cells, 2) if expected_cells else 100.0
                    ),
                }
            )
        result.details["fund_flow"] = details
        if aborted and use_process_workers:
            until = datetime.now(UTC) + timedelta(hours=settings.fund_flow_cooldown_hours)
            reason = (
                f"资金流渠道连续 {consecutive_failures} 段失败，"
                f"剩余 {remaining} 段未抓取，冷却 {settings.fund_flow_cooldown_hours} 小时"
            )
            try:
                set_channel_cooldown(conn, until, reason, FUND_FLOW_CHANNEL)
                details["cooldown_until"] = until.isoformat()
            except Exception as exc:  # noqa: BLE001 - 冷却写入失败不影响本次结果
                logger.warning("资金流渠道冷却记录失败：{}", exc)
        elif use_process_workers and written > 0:
            try:
                clear_channel_cooldown(conn, FUND_FLOW_CHANNEL)
            except Exception as exc:  # noqa: BLE001 - 冷却清理失败不影响本次结果
                logger.warning("资金流渠道冷却清理失败：{}", exc)

        if aborted:
            snapshot_note = (
                f"，已用数据中心快照补齐 {snapshot_date}（{snapshot_filled} 行）"
                if snapshot_filled
                else "，数据中心快照也未能补齐当日"
            )
            result.failures["fund_flow"] = (
                f"资金流历史接口疑似不可用，处理 {processed}/{total} 段后提前终止"
                f"（失败 {failed_segments} 段，涉及 {len(failed_symbols)} 只股票）"
                f"{snapshot_note}，冷却 {settings.fund_flow_cooldown_hours} 小时内不再回补"
            )
        elif failed_segments:
            result.failures["fund_flow"] = (
                f"已处理全部 {processed}/{total} 个缺口段；{failed_segments} 段失败，"
                f"涉及 {len(failed_symbols)} 只股票，可在下次增量任务中重试"
            )
        return written

    try:
        _check_alt_cancel(should_cancel)
        if settings.fund_flow_backfill_days > 0:
            run("fund_flow", refresh_fund_flow_history)
        else:
            run("fund_flow", lambda: store_fund_flow(conn, data_source.fund_flow(trade_date)))
        run("limit_pool", lambda: store_limit_pool(conn, data_source.limit_pool(trade_date)))
        run("margin", lambda: store_margin(conn, data_source.margin(trade_date)))
        run("top_traders", lambda: store_top_traders(conn, data_source.top_traders(trade_date)))
        run("etf_share", lambda: store_etf_shares(conn, data_source.etf_share(trade_date)))

        selected = list(symbols)[: settings.symbol_limit]
        event_start = trade_date - timedelta(days=settings.event_lookback_days)
        valuation_start = trade_date - timedelta(days=settings.valuation_lookback_days)
        budget = settings.per_symbol_timeout

        def guarded(kind: str, fn, symbol: str) -> int:
            """单标的超时只丢这一只，剩下的继续；卡死计入 failures 而非静默。"""
            try:
                with fetch_budget(budget):
                    return fn(symbol)
            except StalledFetch as exc:
                result.failures[f"{kind}:{symbol}"] = str(exc)
                logger.warning("{} {}：{}", symbol, kind, exc)
                return 0

        def write_events(symbol: str) -> int:
            return store_events(conn, data_source.events(symbol, event_start, trade_date)).written

        def write_valuation(symbol: str) -> int:
            return store_valuation(conn, data_source.valuation(symbol, valuation_start, trade_date))

        def refresh_events() -> int:
            written = 0
            for symbol in selected:
                _check_alt_cancel(should_cancel)
                written += guarded("events", write_events, symbol)
            return written

        def refresh_valuation() -> int:
            written = 0
            for symbol in selected:
                _check_alt_cancel(should_cancel)
                written += guarded("valuation", write_valuation, symbol)
            return written

        run("events", refresh_events)
        run("valuation", refresh_valuation)

        if settings.weekly and _weekly_due(settings.marker_path, trade_date):
            start_year = trade_date.year - settings.financial_years

            def write_financials(symbol: str) -> int:
                reports, used = data_source.financials(symbol, start_year)
                return store_fetched_reports(conn, reports, used)

            def refresh_financials() -> int:
                written = 0
                for symbol in selected:
                    _check_alt_cancel(should_cancel)
                    written += guarded("financials", write_financials, symbol)
                return written

            run("financials", refresh_financials)
            run("industry", lambda: store_industry(conn, data_source.industry()))
            _mark_weekly(settings.marker_path, trade_date)
        else:
            result.skipped.extend(["financials", "industry"])
        return result
    finally:
        try:
            data_source.close()
        except Exception as exc:  # noqa: BLE001 - 关闭失败无影响
            logger.debug("另类数据源关闭失败：{}", exc)


def _weekly_due(marker: Path, trade_date: date) -> bool:
    try:
        payload = json.loads(Path(marker).read_text(encoding="utf-8"))
        last = date.fromisoformat(str(payload["last_weekly"]))
    except (FileNotFoundError, json.JSONDecodeError, KeyError, ValueError):
        return True
    return (trade_date - last).days >= _WEEKLY_INTERVAL_DAYS


def _mark_weekly(marker: Path, trade_date: date) -> None:
    marker = Path(marker)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps({"last_weekly": trade_date.isoformat()}, ensure_ascii=False),
        encoding="utf-8",
    )
