"""日终主链路默认后端：真实数据源、因子重算、策略出榜、胜率回填与快照。"""

from __future__ import annotations

import hashlib
import json
import os
from bisect import bisect_right
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from psycopg.connection import Connection

from quant.backtest.hit_tracking import HitTrackingSettings, backfill_hit_tracking
from quant.core.config import get_settings
from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.data.adjust import AdjustmentEngine
from quant.data.bar_quality import isolate_liquidity
from quant.data.calendar import open_days
from quant.data.events import load_events
from quant.data.index_members import load_index_daily, load_members_asof
from quant.data.ingestion.alt_refresh import (
    AltRefreshCancelled,
    AltRefreshSettings,
    refresh_alt_data,
)
from quant.data.ingestion.cross_validation import run_cross_validation
from quant.data.ingestion.daily_sync import SyncSummary, sync_symbols_parallel
from quant.data.lhb_scope import LHB_NET_AMOUNT_SQL
from quant.data.news.gate import GATE_FAIL, news_freshness
from quant.data.news.providers import build_providers
from quant.data.news.runner import run_news_ingest
from quant.data.reconcile import check_calendar_gaps, fill_calendar_gaps
from quant.data.turnover_audit import find_ceiling_violations
from quant.factor.engine import FactorData, LocalFactorEngine
from quant.factor.registry import list_factors, load_factor_spec
from quant.factor.storage import load_factor_values, store_factor_values
from quant.factor.values import read_panel, require_full_coverage
from quant.lineage import (
    FactorLineage,
    compute_dataframe_hash,
    record_factor_lineage,
)
from quant.llm.analyst import Analyst
from quant.notify.base import NotifyMessage
from quant.notify.router import NotifyRouter
from quant.pipeline.daily import PipelineContext, PipelineSettings
from quant.pipeline.freshness import run_event_gate
from quant.pipeline.reasons import augment_reason_codes, market_summary
from quant.reporting.decision import build_decision, save_decision, summarize_decision
from quant.strategy.config import StrategyConfig
from quant.strategy.confirm import process_confirm_day
from quant.strategy.engine import ConfigurableStrategy, Signal
from quant.strategy.store import StoredStrategy, effective_strategies, list_strategies, save_signals

_GROWTH_PREFIXES = ("300", "301", "688", "689")
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_LONG_PRICE_CACHE_ATTR = "_quant_default_backend_long_price_cache"
_SNAPSHOT_SCHEMA = pd.Index(
    [
        "strategy_id",
        "strategy_name",
        "trade_date",
        "symbol",
        "rank",
        "score",
        "weight",
        "reason_codes",
        "factor_contributions",
    ]
)


@dataclass
class _SymbolInfo:
    symbol: str
    board: str


# WSL 挂载 Windows 盘时单文件 open 延迟远大于解析成本，逐票串行读分区会把
# 全市场重算拖到小时级；按批并行读，复权计算仍留在主线程（Decimal 非线程安全）。
PRICE_READ_WORKERS = 8
PRICE_READ_BATCH = 512


def _concat_parquets(paths: Sequence[Path]) -> pd.DataFrame:
    frames = [pd.read_parquet(path) for path in paths]
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


class DefaultBackend:
    """默认后端：串起现有 ingestion / factor / strategy / hit-tracking 模块。"""

    def __init__(
        self,
        conn: Connection,
        data_dir: Path,
        settings: PipelineSettings | None = None,
        *,
        log_dir: Path | None = None,
        notify_router: NotifyRouter | None = None,
        daily_sync_reuse: dict[str, Any] | None = None,
        on_ingest_progress: Callable[[str], None] | None = None,
        alt_completed_channels: set[str] | None = None,
        on_alt_work_item: Callable[[str, str, int | None, str | None], None] | None = None,
    ) -> None:
        self.conn = conn
        self.data_dir = Path(data_dir)
        self.settings = settings or PipelineSettings()
        self.log_dir = Path(log_dir) if log_dir is not None else Path("logs")
        self.notify_router = notify_router
        self.daily_sync_reuse = daily_sync_reuse
        self.on_ingest_progress = on_ingest_progress
        self.alt_completed_channels = alt_completed_channels or set()
        self.on_alt_work_item = on_alt_work_item
        self._daily_index_cache: dict[str, list[Path]] | None = None

    def commit(self) -> None:
        self.conn.commit()

    def rollback(self) -> None:
        self.conn.rollback()

    def close(self) -> None:
        self.conn.close()

    # ---- 1. 双源拉当日数据 ----

    def ingest(self, ctx: PipelineContext) -> dict[str, Any]:
        # 日线分区和行情都可能在 ingest 中更新；重试也不能沿用上一轮读取结果。
        self._daily_index_cache = None
        if hasattr(ctx, _LONG_PRICE_CACHE_ATTR):
            delattr(ctx, _LONG_PRICE_CACHE_ATTR)
        stock_list = self._refresh_stock_list()
        infos = self._trading_symbols(ctx.trade_date)
        ctx.symbols = [info.symbol for info in infos]
        if not infos:
            raise RuntimeError("股票池为空（stock 表无可交易日标的）")

        reused = self.daily_sync_reuse
        partial_reuse = reused is not None and reused.get("partial") is True
        if reused is not None and not partial_reuse:
            result = reused["result"]
            summary = SyncSummary(
                written=int(result["written"]),
                ok=int(result["ok"]),
                up_to_date=int(result["up_to_date"]),
                empty=int(result["empty"]),
                failures=dict(result["failures"]),
            )
            if self.on_ingest_progress is not None:
                self.on_ingest_progress(f"复用前置任务 #{reused['task_id']}，跳过全市场日线抓取")
        else:
            result = reused["result"] if reused is not None else {}
            summary = SyncSummary(
                written=int(result.get("written", 0)),
                ok=int(result.get("ok", 0)),
                up_to_date=int(result.get("up_to_date", 0)),
                empty=int(result.get("empty", 0)),
            )
            previous_failures = result.get("failures", {})
            symbols_to_sync = (
                [symbol for symbol in ctx.symbols if symbol in previous_failures]
                if partial_reuse
                else list(ctx.symbols)
            )
            if partial_reuse and reused is not None and self.on_ingest_progress is not None:
                self.on_ingest_progress(
                    f"复用前置任务 #{reused['task_id']} 的成功单元，"
                    f"仅补拉 {len(symbols_to_sync)} 只失败标的"
                )

            def report_sync_progress(done: int, total: int, current: SyncSummary) -> None:
                if self.on_ingest_progress is not None:
                    self.on_ingest_progress(f"日线同步 {done}/{total}：{current.status_text()}")

            if symbols_to_sync:
                sync_start = ctx.trade_date - timedelta(days=7)
                expected_by_symbol = self._daily_expected_days(infos, sync_start, ctx.trade_date)
                synced = sync_symbols_parallel(
                    self.data_dir,
                    symbols_to_sync,
                    sync_start,
                    ctx.trade_date,
                    workers=self.settings.daily_sync_workers,
                    log_dir=self.log_dir,
                    progress_every=100,
                    on_progress=report_sync_progress,
                    expected_by_symbol=expected_by_symbol,
                )
                if partial_reuse:
                    summary.written += synced.written
                    summary.ok += synced.ok
                    summary.up_to_date += synced.up_to_date
                    summary.empty += synced.empty
                    summary.failures = synced.failures
                else:
                    summary = synced
        failures = summary.failures
        if len(failures) == len(ctx.symbols):
            raise RuntimeError(f"全部 {len(ctx.symbols)} 只股票拉取失败")

        if self.on_ingest_progress is not None:
            self.on_ingest_progress("另类数据刷新中")
        alt = self._refresh_alt(ctx, ctx.symbols, failures)
        if self.on_ingest_progress is not None:
            self.on_ingest_progress("另类数据刷新完成")
        detail: dict[str, Any] = {
            "symbols": len(ctx.symbols),
            "written": summary.written,
            "workers": self.settings.daily_sync_workers,
            "ok": summary.ok,
            "up_to_date": summary.up_to_date,
            "empty": summary.empty,
            "failed": len(failures),
            "failures": dict(list(failures.items())[:20]),
            "daily_sync_reused": reused is not None,
            "daily_sync_partial_reuse": partial_reuse,
            "reused_task_id": reused["task_id"] if reused is not None else None,
            "stock_list": stock_list,
            "alt": alt,
        }
        if alt.get("failures"):
            detail["warn"] = True
        return detail

    def _refresh_stock_list(self) -> dict[str, Any]:
        """刷新三交易所股票列表，新上市标的当天进入股票池。

        失败只告警不阻断日终：列表接口异常不应让行情、因子链路一起停摆。
        """
        if not self.settings.refresh_stock_list:
            return {"skipped": True}
        try:
            from quant.data.ingestion.akshare_adapter import AkShareAdapter
            from quant.data.store import store_stock_list

            stocks = AkShareAdapter().fetch_stock_list()
            written = store_stock_list(self.conn, stocks)
            logger.info("股票列表刷新：{} 只", written)
            return {"count": written}
        except Exception as exc:  # noqa: BLE001 - 列表刷新是旁路
            logger.warning("股票列表刷新失败（不阻断日终）：{}", exc)
            return {"error": f"{type(exc).__name__}: {exc}"}

    def _refresh_alt(
        self,
        ctx: PipelineContext,
        symbols: list[str],
        failures: dict[str, str],
    ) -> dict[str, Any]:
        """另类数据刷新：单项/整体失败只计入 failures，不阻断主链路。"""
        if not self.settings.alt_data:
            return {"skipped": True}
        settings = AltRefreshSettings(
            symbol_limit=self.settings.alt_symbol_limit,
            fund_flow_backfill_days=self.settings.fund_flow_backfill_days,
            per_symbol_timeout=self.settings.alt_per_symbol_timeout,
            marker_path=self.data_dir / "alt_refresh_marker.json",
        )
        try:
            result = refresh_alt_data(
                self.conn,
                ctx.trade_date,
                symbols,
                settings=settings,
                should_cancel=ctx.should_cancel,
                completed_channels=self.alt_completed_channels,
                on_work_item=self.on_alt_work_item,
                on_progress=self.on_ingest_progress,
            )
            self.conn.commit()
        except AltRefreshCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - 整体另类刷新失败不阻断日线主链路
            failures["alt:refresh"] = f"{type(exc).__name__}: {exc}"
            logger.warning("另类数据整体刷新失败：{}", exc)
            return {"failures": {"refresh": failures["alt:refresh"]}}
        failures.update({f"alt:{key}": value for key, value in result.failures.items()})
        return result.to_dict()

    # ---- 2. 交叉校验 + 日历对账补缺 ----

    def cross_check(self, ctx: PipelineContext) -> dict[str, Any]:
        gaps = check_calendar_gaps(self.conn, ctx.trade_date, ctx.trade_date)
        filled = fill_calendar_gaps(self.conn, gaps)
        self.conn.commit()

        detail: dict[str, Any] = {"calendar_gaps": len(gaps), "filled": filled}
        sample = ctx.symbols[: self.settings.cross_check_symbols]
        if sample:
            report = run_cross_validation(sample, [ctx.trade_date], log_dir=self.log_dir)
            detail.update({"checked": len(sample), "discrepancies": len(report)})
            if len(report):
                detail["sample"] = report.head(20).to_dict(orient="records")

        # 事件台账的新鲜度必须在**当天**报错：期中分红落后时 qfq 缺的是加回额，
        # 等到锚点对照发现偏差已经过去了整轮行情（票 58 验收 3）。
        gate = run_event_gate(self.conn, self.data_dir, ctx.trade_date)
        breaches = [item for item in gate if not item.ok]
        detail["event_gate"] = [item.to_dict() for item in gate]
        if breaches:
            detail["warn"] = True
            logger.warning(
                "事件门禁未通过 {} 项：{}",
                len(breaches),
                "；".join(f"{item.name}—{item.detail}" for item in breaches),
            )
        return detail

    # ---- 3. 复权事件修正检测 ----

    def adjust(self, ctx: PipelineContext) -> dict[str, Any]:
        start = ctx.trade_date - timedelta(days=self.settings.adjust_lookback_days)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ex_date
                FROM corporate_event
                WHERE ex_date BETWEEN %s AND %s
                ORDER BY ex_date
                """,
                (start, ctx.trade_date),
            )
            event_dates = [row[0] for row in cur.fetchall()]

        if not event_dates:
            ctx.recompute_dates = [ctx.trade_date]
            return {"events": 0, "recompute_dates": 1}

        recompute = self._trading_dates(event_dates[0], ctx.trade_date)
        ctx.recompute_dates = recompute or [ctx.trade_date]
        logger.info(
            "检测到 {} 个除权日，重算 {} 个交易日因子",
            len(event_dates),
            len(ctx.recompute_dates),
        )
        return {
            "events": len(event_dates),
            "first_ex_date": event_dates[0].isoformat(),
            "recompute_dates": len(ctx.recompute_dates),
        }

    # ---- 4. 增量因子重算 ----

    def factors(self, ctx: PipelineContext) -> dict[str, Any]:
        configs = self._configs_for_day(ctx)
        strategy_names = {name for item in configs for name in item.config.factor_names}
        specs = list_factors(self.conn)
        registered = {spec.name for spec in specs}
        active = {spec.name for spec in specs if spec.status == "active"}
        # 生产因子 = 策略引用 ∪ 注册表全部 active 因子
        names = sorted(strategy_names | active)
        if not names:
            return {"factors": 0, "rows": 0, "skipped": 0}

        spec_by_name = {spec.name: spec for spec in specs}
        lookback = max(
            [self.settings.factor_lookback_days]
            + [
                int(load_factor_spec(spec_by_name[name]).metadata.get("history_days", 0))
                for name in names
                if name in spec_by_name
            ]
        )
        start = min(ctx.recompute_dates) - timedelta(days=lookback)
        data = self._build_factor_data(ctx.symbols, start, ctx.trade_date, ctx=ctx)
        engine = LocalFactorEngine(self.conn)
        input_hash = _factor_data_hash(data)

        rows = 0
        computed: list[str] = []
        skipped: list[str] = []
        lineage_failures: dict[str, str] = {}
        for name in names:
            if name not in registered:
                logger.warning(
                    "因子 {} 未注册，跳过计算（先运行 scripts/bootstrap_factors.py）",
                    name,
                )
                skipped.append(name)
                continue
            if name not in active:
                logger.warning("因子 {} 非 active 状态，跳过计算", name)
                skipped.append(name)
                continue
            values = engine.compute_with_preprocess(name, data)
            if values is None or values.empty:
                skipped.append(name)
                continue
            wanted = set(ctx.recompute_dates)
            mask = [_as_date_value(idx) in wanted for idx in values.index]
            subset = cast(pd.DataFrame, values.loc[mask])
            if subset.empty:
                skipped.append(name)
                continue
            rows += store_factor_values(self.data_dir, name, subset)
            computed.append(name)
            try:
                spec = spec_by_name[name]
                record_factor_lineage(
                    self.conn,
                    FactorLineage(
                        factor_name=name,
                        factor_version=spec.version,
                        data_snapshot_date=ctx.trade_date,
                        preprocess_params={"steps": list(spec.preprocess)},
                        compute_params=dict(spec.params),
                        input_hash=input_hash,
                        output_hash=compute_dataframe_hash(subset),
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - 血缘失败不阻断因子落盘
                lineage_failures[name] = f"{type(exc).__name__}: {exc}"
                logger.error("因子 {} 血缘写入失败：{}", name, exc)
        detail: dict[str, Any] = {
            "factors": len(computed),
            "skipped": len(skipped),
            "skipped_names": skipped[:20],
            "rows": rows,
            "dates": len(ctx.recompute_dates),
            "lineage": len(computed) - len(lineage_failures),
        }
        if lineage_failures:
            detail["warn"] = True
            detail["lineage_failures"] = dict(list(lineage_failures.items())[:20])
        return detail

    # ---- 回测输入（API 复用） ----

    def price_bars(
        self,
        symbols: Sequence[str],
        start: date,
        end: date,
        *,
        ctx: PipelineContext | None = None,
    ) -> pd.DataFrame:
        """后复权日线（open/close 等使用 hfq 口径），供模拟组合等下游复用。"""
        bars = to_hfq_bars(self._load_long_prices(symbols, start, end, ctx=ctx))
        if not bars.empty and "trade_date" not in bars.columns and "date" in bars.columns:
            bars = bars.rename(columns={"date": "trade_date"})
        return bars

    def backtest_inputs(
        self,
        config: StrategyConfig,
        start: date,
        end: date,
        symbols: Sequence[str] | None = None,
        universe_index: str | None = None,
        factor_versions: dict[str, int] | None = None,
    ) -> tuple[dict[str, pd.DataFrame], pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        """准备一次策略回测所需的因子面板、截面元数据、行情与基准。

        股票池来源分三种：显式 symbols、指数 as-of 成分、全市场（上市/退市过滤）。
        指数池固定在回测起始日之前最近一期快照，缺快照直接拒绝，不回退当前成分。
        """
        if symbols is not None and universe_index is not None:
            raise ValueError("symbols 与 universe_index 不能同时指定")
        requested_symbols = list(symbols) if symbols is not None else None
        universe_source = "all"
        member_snap_date: date | None = None
        index_code: str | None = None
        if requested_symbols is not None:
            universe_source = "explicit"
        elif universe_index is not None:
            index_code = universe_index.strip().upper()
            resolved = load_members_asof(self.data_dir, start, index_code)
            if resolved is None:
                raise ValueError(
                    f"缺少 {index_code} 在 {start.isoformat()} 前的成分快照，拒绝回测；"
                    "不回退为当前成分或全市场"
                )
            member_snap_date, members = resolved
            requested_symbols = sorted({str(symbol) for symbol in members["symbol"]})
            if not requested_symbols:
                raise ValueError(f"{index_code} {member_snap_date} 成分快照为空，无法回测")
            universe_source = "index"
        universe = (
            self._backtest_symbols(start, end)
            if requested_symbols is None
            else self._backtest_symbols(start, end, requested_symbols)
        )
        if not universe:
            if requested_symbols is not None:
                raise ValueError("指定股票在回测区间内不存在、尚未上市或已退市，无法回测")
            raise RuntimeError("股票池为空，无法回测")
        if factor_versions:
            panels = self._load_panels(
                config, start, end, versions=factor_versions, historical=True
            )
        else:
            panels = self._load_panels(config, start, end)
        bars = self._load_long_prices(universe, start, end)
        meta = self._build_meta(universe, start, end, long=bars)
        if meta.empty:
            if requested_symbols is not None:
                raise ValueError(f"指定股票在 {start}~{end} 无有效行情数据，无法回测")
            raise ValueError(f"{start}~{end} 缺少行情数据，无法回测")
        benchmark = load_index_daily(self.data_dir, config.backtest.benchmark)
        if benchmark is None or benchmark.empty:
            raise ValueError(
                f"缺少基准 {config.backtest.benchmark} 日线（data/snapshots/index_daily_*.parquet）"
            )
        execution_bars = to_hfq_bars(bars)
        if universe_source == "index" and member_snap_date is not None:
            universe_label = f"{index_code} 成分（as-of {member_snap_date.isoformat()}）"
        elif universe_source == "explicit":
            universe_label = "指定股票列表"
        else:
            universe_label = "全市场（按上市/退市过滤，非指数成分）"
        execution_bars.attrs["universe"] = {
            "source": universe_source,
            "label": universe_label,
            "index_code": index_code,
            "member_snap_date": member_snap_date.isoformat() if member_snap_date else None,
            "size": len(universe),
            "industry_version": self._industry_version(end),
        }
        if self.conn is not None:
            universe_set = set(universe)
            execution_bars.attrs["corporate_events"] = [
                event
                for event in load_events(self.conn)
                if event.symbol in universe_set and start <= event.ex_date <= end
            ]
        return panels, meta, execution_bars, benchmark

    def _backtest_symbols(
        self,
        start: date,
        end: date,
        symbols: Sequence[str] | None = None,
    ) -> list[str]:
        """回测股票池：区间结束前已上市、且未在区间开始前退市的标的。"""
        requested: list[str] | None = None
        if symbols is not None:
            requested = list(
                dict.fromkeys(
                    str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()
                )
            )
            if not requested:
                raise ValueError("回测股票范围为空，请指定至少一只股票")
        with self.conn.cursor() as cur:
            if requested is None:
                cur.execute(
                    """
                    SELECT s.symbol
                    FROM stock s
                    LEFT JOIN delisting_info d ON d.symbol = s.symbol
                    WHERE s.list_date <= %s
                      AND (d.delist_date IS NULL OR d.delist_date > %s)
                    ORDER BY s.symbol
                    """,
                    (end, start),
                )
            else:
                cur.execute(
                    """
                    SELECT s.symbol
                    FROM stock s
                    LEFT JOIN delisting_info d ON d.symbol = s.symbol
                    WHERE s.list_date <= %s
                      AND (d.delist_date IS NULL OR d.delist_date > %s)
                      AND s.symbol = ANY(%s)
                    ORDER BY s.symbol
                    """,
                    (end, start, requested),
                )
            return [str(row[0]) for row in cur.fetchall()]

    # ---- 5. 策略打分 ----

    def signals(self, ctx: PipelineContext) -> dict[str, Any]:
        configs = self._configs_for_day(ctx)
        if not configs:
            ctx.signals = {}
            return {"strategies": 0, "signals": 0}

        start = ctx.trade_date - timedelta(days=self.settings.factor_lookback_days)
        meta = self._build_meta(ctx.symbols, start, ctx.trade_date, ctx=ctx)
        if meta.empty:
            raise ValueError(f"缺少 {ctx.trade_date} 之前的行情数据，无法构建截面")
        if ctx.trade_date not in set(meta.index.get_level_values("trade_date")):
            raise ValueError(f"meta 缺少 {ctx.trade_date} 截面")

        counts: dict[str, int] = {}
        failures: dict[str, str] = {}
        unavailable: dict[str, list[str]] = {}
        panel_cache: dict[tuple[str, date, date], pd.DataFrame] = {}
        for item in configs:
            name = item.config.name
            ctx.filter_unavailable.pop(item.strategy_id, None)
            strategy: ConfigurableStrategy | None = None
            try:
                versions = getattr(item, "lineage", {}).get("factor_versions") or {}
                panels = self._load_panels(
                    item.config, start, ctx.trade_date, cache=panel_cache, versions=versions
                )
                strategy = ConfigurableStrategy(item.config, factor_panels=panels, meta=meta)
                generated = strategy.generate_signals(ctx.trade_date)
            except Exception as exc:  # noqa: BLE001 - 单策略失败出空榜
                failures[name] = f"{type(exc).__name__}: {exc}"
                logger.error("策略 {} 打分失败：{}", name, exc)
                generated = []
            result_filter = strategy.last_filter if strategy is not None else None
            skipped = list(result_filter.unavailable) if result_filter else []
            if skipped:
                unavailable[name] = skipped
                ctx.filter_unavailable[item.strategy_id] = skipped
                logger.warning(
                    "策略 {} 当日硬过滤不可判定（输入整列无值），已跳过而不是全数淘汰：{}",
                    name,
                    skipped,
                )
            ctx.signals[item.strategy_id] = generated
            ctx.strategy_names[item.strategy_id] = name
            counts[name] = len(generated)

        if failures and len(failures) == len(configs):
            raise RuntimeError(f"全部 {len(configs)} 个策略打分失败")
        detail = {
            "strategies": len(configs),
            "signals": sum(counts.values()),
            "failures": failures,
        }
        if unavailable:
            detail["filter_unavailable"] = unavailable
        return detail

    # ---- 6. 榜单 + 原因标签落库 ----

    def publish(self, ctx: PipelineContext) -> dict[str, Any]:
        published: dict[str, int] = {}
        dropped: dict[str, int] = {}
        unreliable: dict[str, list[str]] = {}
        for strategy_id, generated in ctx.signals.items():
            name = ctx.strategy_names.get(strategy_id, str(strategy_id))
            enriched = augment_reason_codes(self.conn, ctx.trade_date, generated)
            ctx.signals[strategy_id] = enriched
            write = save_signals(self.conn, strategy_id, ctx.trade_date, enriched)
            published[name] = write.inserted
            if write.deleted:
                dropped[name] = write.deleted
            if ctx.filter_unavailable.get(strategy_id):
                unreliable[name] = list(ctx.filter_unavailable[strategy_id])
        self.conn.commit()
        summary = market_summary(self.conn, ctx.trade_date)
        detail: dict[str, Any] = {"published": published, "market": summary}
        if dropped:
            detail["dropped"] = dropped
            detail["dropped_reason"] = "本次榜单掉出的旧行，已从库里删除（票 57 整集替换）"
        if unreliable:
            detail["unreliable"] = unreliable
            detail["unreliable_reason"] = "硬过滤输入整列无值而被跳过，榜单可能含本应被排除的标的"
        return detail

    # ---- 7. 新闻/公告（票 62）----

    def news(self, ctx: PipelineContext) -> dict[str, Any]:
        """抓当日信号池标的的新闻；无 provider 直接 skipped，失败只 warn 不阻断。"""
        if not self.settings.news:
            return {"skipped": True, "reason": "news 步已关闭"}
        config = get_settings()
        providers = build_providers(config)
        if not providers:
            return {"skipped": True, "reason": "未配置新闻 provider（QUANT_NEWS_PROVIDERS）"}
        symbols = sorted({sig.symbol for signals in ctx.signals.values() for sig in signals})
        report = run_news_ingest(
            self.conn,
            providers,
            trade_date=ctx.trade_date,
            symbols=symbols,
            lookback_days=self.settings.news_lookback_days,
            limit=self.settings.news_limit,
            batch=f"pipeline_{ctx.trade_date.isoformat()}",
        )
        self.conn.commit()
        gate = news_freshness(self.conn, ctx.trade_date)
        detail = report.to_dict()
        detail["symbols_requested"] = len(symbols)
        detail["gate"] = {"status": gate.status, "detail": gate.detail}
        if not symbols:
            detail["market_only"] = True
        if report.failed or gate.status == GATE_FAIL:
            detail["warn"] = True
        return detail

    # ---- 8. 次日确认：回填昨日 + 生成今日条件 ----

    def confirm(self, ctx: PipelineContext) -> dict[str, Any]:
        configs = [item for item in self._configs_for_day(ctx) if item.config.confirm]
        if not configs:
            return {"skipped": True, "reason": "无启用次日确认规则的策略"}
        max_lookback = max(
            item.config.confirm.lookback_days for item in configs if item.config.confirm
        )
        start = ctx.trade_date - timedelta(days=max_lookback * 2 + 30)
        long = self._load_long_prices(ctx.symbols, start, ctx.trade_date, ctx=ctx)
        if long.empty:
            return {"skipped": True, "reason": "缺少行情数据", "warn": True}

        strategies = [(item.strategy_id, item.name, item.config) for item in configs]
        detail = process_confirm_day(
            self.conn,
            trade_date=ctx.trade_date,
            strategies=strategies,
            signals_by_strategy=ctx.signals,
            prices=long,
        )
        self.conn.commit()
        return detail

    # ---- 9. 事后胜率回填 ----

    def hit_tracking(self, ctx: PipelineContext) -> dict[str, Any]:
        if not self.settings.hit_tracking:
            return {"skipped": True}
        start = ctx.trade_date - timedelta(days=60)
        try:
            result = backfill_hit_tracking(
                self.conn,
                self.data_dir,
                start=start,
                end=ctx.trade_date,
                settings=HitTrackingSettings(),
            )
        finally:
            self.conn.commit()
        return result.to_dict()

    # ---- 9.5 模拟组合回放 ----

    def paper_portfolio(self, ctx: PipelineContext) -> dict[str, Any]:
        from quant.portfolio.paper import rebuild_paper_portfolios

        try:
            rows = rebuild_paper_portfolios(
                self.conn,
                self.data_dir,
                trade_date=ctx.trade_date,
                bars_loader=lambda symbols, start, end: self.price_bars(
                    symbols, start, end, ctx=ctx
                ),
            )
        finally:
            self.conn.commit()
        failed = [row for row in rows if row.get("error")]
        from quant.core.config import get_settings

        switches = get_settings()
        shadow = {}
        if switches.research_ai_enabled and switches.research_shadow_enabled:
            from quant.research_ai.shadow_daily import run_daily

            with self.conn.transaction():
                shadow = run_daily(self, ctx)
        return {
            "warn": bool(failed or shadow.get("alerts")),
            **({"shadow": shadow} if shadow else {}),
            "portfolios": len(rows),
            "nav_days": sum(int(row.get("nav_days") or 0) for row in rows),
            "failed": len(failed),
        }

    def strategy_health(self, ctx: PipelineContext) -> dict[str, Any]:
        from quant.strategy.health import evaluate_strategy_health

        try:
            summary = evaluate_strategy_health(self.conn, router=self.notify_router)
        finally:
            self.conn.commit()
        return summary

    # ---- 10. 决策仪表盘 ----

    def decision(self, ctx: PipelineContext) -> dict[str, Any]:
        payload = build_decision(self.conn, self.data_dir, ctx.trade_date)
        changed = save_decision(self.conn, payload)
        self.conn.commit()
        lines = summarize_decision(payload)
        counts = {name: 0 for name in ("关注", "观望", "回避")}
        for card in payload.get("cards") or []:
            conclusion = card.get("conclusion")
            if conclusion in counts:
                counts[conclusion] += 1
        quality = payload.get("data_quality") or {}
        ctx.details["decision"] = {
            "cards": len(payload.get("cards") or []),
            "conclusions": counts,
            "degraded": quality.get("degraded_cards") or [],
            "gates": [
                {"name": gate.get("name"), "status": gate.get("status")}
                for gate in quality.get("gates") or []
            ],
            "summary_lines": lines,
        }
        return {
            "cards": len(payload.get("cards") or []),
            "conclusions": counts,
            "degraded": len(quality.get("degraded_cards") or []),
            "gates": {gate.get("name"): gate.get("status") for gate in quality.get("gates") or []},
            "changed": changed,
        }

    # ---- 11. LLM 主导分析（票 64；默认关闭，不进信号路径）----

    def llm_analysis(self, ctx: PipelineContext) -> dict[str, Any]:
        analyst = Analyst(conn=self.conn)
        if not analyst.available:
            return {"status": "disabled", "skipped": True, "count": 0, "committed": 0}
        result = analyst.run_for_date(self.conn, self.data_dir, ctx.trade_date)
        ctx.details["llm_analysis"] = result
        return {
            "status": result.get("status"),
            "count": result.get("count", 0),
            "committed": result.get("committed", 0),
            "skipped": bool(result.get("skipped")),
        }

    # ---- 12. 快照落盘 + 仪表盘推送 ----

    def delivery(self, ctx: PipelineContext) -> dict[str, Any]:
        path: Path | None = None
        if self.settings.snapshot:
            path = self._write_snapshot(ctx)
        decision = ctx.details.get("decision") or {}
        lines = list(decision.get("summary_lines") or [])
        sent = False
        if lines and self.notify_router is not None:
            run_id = ctx.details.get("run_id")
            dedupe_key = (
                f"report:{ctx.trade_date}:{run_id}"
                if run_id is not None
                else f"report:{ctx.trade_date}"
            )
            try:
                report = self.notify_router.send(
                    NotifyMessage(
                        kind="report",
                        title=f"决策仪表盘 {ctx.trade_date}",
                        text="\n".join(lines),
                        trade_date=ctx.trade_date,
                        dedupe_key=dedupe_key,
                    )
                )
                sent = report.ok
                for item in report.results:
                    if not item.ok:
                        logger.warning("仪表盘推送 {} 失败：{}", item.channel, item.detail)
            except Exception as exc:  # noqa: BLE001 - 推送失败不影响落盘
                logger.error("仪表盘推送失败：{}", exc)
        if sent:
            ctx.details["report_sent"] = True
        detail: dict[str, Any] = {
            "strategies": len(ctx.signals),
            "decision_cards": int(decision.get("cards") or 0),
            "report_sent": sent,
        }
        if path is not None:
            detail["snapshot"] = str(path)
        else:
            detail["snapshot_skipped"] = True
        return detail

    # ---- 13. 提醒中心规则 ----

    def alert_rules(self, ctx: PipelineContext) -> dict[str, Any]:
        from quant.alerts.rules import evaluate_rules

        try:
            summary = evaluate_rules(self.conn, router=self.notify_router, today=ctx.trade_date)
        finally:
            self.conn.commit()
        return summary

    # ---- 内部：股票池与数据组装 ----

    def _daily_expected_days(
        self, infos: Sequence[_SymbolInfo], start: date, end: date
    ) -> dict[str, set[date]]:
        """按交易日历和上市/退市边界确定每票必须存在的日线日期。"""
        days = open_days(self.conn, start, end)
        symbols = [info.symbol for info in infos]
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.symbol, s.list_date, d.delist_date
                FROM stock s
                LEFT JOIN delisting_info d ON d.symbol = s.symbol
                WHERE s.symbol = ANY(%s)
                """,
                (symbols,),
            )
            rows = cur.fetchall()
        metadata = {str(row[0]): (row[1], row[2]) for row in rows}
        return {
            info.symbol: {
                day
                for day in days
                if day >= metadata[info.symbol][0]
                and (metadata[info.symbol][1] is None or day < metadata[info.symbol][1])
            }
            for info in infos
        }

    def _trading_symbols(self, trade_date: date) -> list[_SymbolInfo]:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.symbol, s.board
                FROM stock s
                LEFT JOIN delisting_info d ON d.symbol = s.symbol
                WHERE s.list_date <= %s
                  AND (d.delist_date IS NULL OR d.delist_date > %s)
                ORDER BY s.symbol
                """,
                (trade_date, trade_date),
            )
            rows = cur.fetchall()
        return [_SymbolInfo(symbol=str(row[0]), board=str(row[1] or "")) for row in rows]

    def _trading_dates(self, start: date, end: date) -> list[date]:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT cal_date FROM trade_calendar
                WHERE cal_date BETWEEN %s AND %s AND is_open
                ORDER BY cal_date
                """,
                (start, end),
            )
            return [row[0] for row in cur.fetchall()]

    def _configs_for_day(self, ctx: PipelineContext) -> list[StoredStrategy]:
        if ctx.effective_configs is None:
            ctx.effective_configs = self._active_configs(ctx.trade_date)
        return ctx.effective_configs

    def _active_configs(self, trade_date: date) -> list[StoredStrategy]:
        stored = list_strategies(self.conn, status="active")
        latest: dict[str, StoredStrategy] = {}
        for item in stored:
            current = latest.get(item.name)
            if current is None or item.version > current.version:
                latest[item.name] = item
        chosen = [
            item
            for name, item in sorted(latest.items())
            if not self.settings.strategies or name in self.settings.strategies
        ]
        return effective_strategies(self.conn, chosen, trade_date)

    def _daily_index(self) -> dict[str, list[Path]]:
        """symbol → 年分区路径，避免逐票全量 glob（全市场回测的关键性能点）。"""
        if self._daily_index_cache is not None:
            return self._daily_index_cache
        index: dict[str, list[Path]] = {}
        root = self.data_dir / "daily"
        if root.exists():
            for year_dir in sorted(root.glob("year=*")):
                for path in year_dir.glob("symbol=*.parquet"):
                    index.setdefault(path.stem.removeprefix("symbol="), []).append(path)
        self._daily_index_cache = index
        return index

    def _window_paths(self, paths: list[Path], start: date) -> list[Path]:
        """只读 start 所在年及之后的年分区。

        窗口内某日 t 的 qfq 系数只取决于 (t, 序列末日] 之间的事件，而每个这类事件的
        前一收盘价所在日都 ≥ t ≥ start；早于 start 的行既不改锚点（序列末日），
        也不参与窗口内任何日期的系数，故丢旧年只减读取量、不改数值。
        """
        kept: list[Path] = []
        for path in paths:
            label = path.parent.name.removeprefix("year=")
            if not label.isdigit() or int(label) >= start.year:
                kept.append(path)
        return kept

    @staticmethod
    def _context_long_price_cache(
        ctx: PipelineContext,
    ) -> dict[tuple[tuple[str, ...], date, date], pd.DataFrame]:
        cache = getattr(ctx, _LONG_PRICE_CACHE_ATTR, None)
        if cache is None:
            cache = {}
            setattr(ctx, _LONG_PRICE_CACHE_ATTR, cache)
        return cast(dict[tuple[tuple[str, ...], date, date], pd.DataFrame], cache)

    def _load_long_prices(
        self,
        symbols: Sequence[str],
        start: date,
        end: date,
        *,
        ctx: PipelineContext | None = None,
    ) -> pd.DataFrame:
        if ctx is None:
            return self._read_long_prices(symbols, start, end)
        cache = self._context_long_price_cache(ctx)
        key = (tuple(symbols), start, end)
        if key not in cache:
            cache[key] = self._read_long_prices(symbols, start, end)
        # 各步骤拿到独立副本，调用方的列改写不会污染后续 signals / confirm。
        return cache[key].copy()

    def _read_long_prices(self, symbols: Sequence[str], start: date, end: date) -> pd.DataFrame:
        engine = AdjustmentEngine(load_events(self.conn))
        index = self._daily_index()
        pending = [(symbol, self._window_paths(index.get(symbol, []), start)) for symbol in symbols]
        pending = [(symbol, paths) for symbol, paths in pending if paths]
        if not pending:
            return pd.DataFrame()

        frames: list[pd.DataFrame] = []
        # WSL 挂 Windows 盘时单文件 open 延迟占主导，故分批并行读；复权仍串行（Decimal 计算）
        with ThreadPoolExecutor(max_workers=PRICE_READ_WORKERS) as pool:
            for offset in range(0, len(pending), PRICE_READ_BATCH):
                batch = pending[offset : offset + PRICE_READ_BATCH]
                raws = pool.map(_concat_parquets, [paths for _, paths in batch])
                for (symbol, _), raw in zip(batch, raws, strict=True):
                    if raw.empty:
                        continue
                    raw = cast(pd.DataFrame, raw.sort_values("date").reset_index(drop=True))
                    raw["date"] = pd.to_datetime(raw["date"]).dt.date
                    hfq = cast(pd.DataFrame, engine.calculate_hfq(symbol, raw))
                    window = cast(
                        pd.DataFrame,
                        hfq[(hfq["date"] >= start) & (hfq["date"] <= end)].copy(),
                    )
                    if window.empty:
                        continue
                    window["symbol"] = symbol
                    frames.append(window)
        if not frames:
            return pd.DataFrame()
        return isolate_liquidity(pd.concat(frames, ignore_index=True))

    def _social_panels(
        self, symbols: Sequence[str], start: date, end: date
    ) -> dict[str, pd.DataFrame]:
        """按 09:30 可见性把社区标注落到交易日，供票 72 的两个舆情因子使用。

        标题匹配（source='title'）在 SQL 层直接排除；窗口前多取 15 个自然日，
        让 5 日滚动热度在窗口首日就有历史。
        """
        warmup = start - timedelta(days=15)
        trade_dates = self._trading_dates(warmup, end)
        if not trade_dates:
            return {}
        start_dt = datetime.combine(warmup, time.min, tzinfo=_SHANGHAI)
        end_dt = datetime.combine(end, time(23, 59, 59), tzinfo=_SHANGHAI)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.platform, p.author_id, p.published_at, s.symbol, s.source
                FROM social_post_symbol s
                JOIN social_post p
                  ON p.platform = s.platform AND p.post_id = s.post_id
                WHERE s.source <> 'title'
                  AND p.published_at >= %s AND p.published_at <= %s
                """,
                (start_dt, end_dt),
            )
            rows = cur.fetchall()
            if not rows:
                return {}
            cur.execute(
                """
                SELECT DISTINCT ON (platform, author_id)
                       platform, author_id, rank
                FROM social_author_score
                ORDER BY platform, author_id, score_date DESC
                """
            )
            top_authors = {
                (str(platform), str(author_id))
                for platform, author_id, rank in cur.fetchall()
                if rank is not None and int(rank) <= 50
            }

        index = pd.DatetimeIndex([pd.Timestamp(day) for day in trade_dates])
        columns = pd.Index([str(symbol) for symbol in symbols])
        counts = pd.DataFrame(0.0, index=index, columns=columns)
        mentions = pd.DataFrame(np.nan, index=index, columns=columns)
        keys = [datetime.combine(day, time(9, 30), tzinfo=_SHANGHAI) for day in trade_dates]
        covered = np.zeros(len(index), dtype=bool)
        for platform, author_id, published_at, symbol, _source in rows:
            key = str(symbol)
            if key not in counts.columns or published_at is None:
                continue
            published = published_at
            if published.tzinfo is None:
                published = published.replace(tzinfo=_SHANGHAI)
            pos = bisect_right(keys, published.astimezone(_SHANGHAI))
            if pos >= len(trade_dates):
                continue
            counts.iat[pos, counts.columns.get_loc(key)] += 1.0
            covered[pos] = True
            if (str(platform), str(author_id)) in top_authors:
                mentions.iat[pos, mentions.columns.get_loc(key)] = 1.0
        if not covered.any():
            return {}
        mentions.loc[covered] = mentions.loc[covered].fillna(0.0)
        return {"social_heat_counts": counts, "social_author_mentions": mentions}

    def _build_factor_data(
        self,
        symbols: Sequence[str],
        start: date,
        end: date,
        *,
        ctx: PipelineContext | None = None,
    ) -> FactorData:
        long = self._load_long_prices(symbols, start, end, ctx=ctx)
        if long.empty:
            return FactorData()

        def pivot(column: str) -> pd.DataFrame:
            if column not in long.columns:
                return pd.DataFrame()
            return cast(
                pd.DataFrame,
                long.pivot(index="date", columns="symbol", values=column).sort_index(),
            )

        industry = self._industry_panel(symbols, start, end)
        circ_mv = self._circ_mv_panel(long)
        close = pivot("hfq_close")
        is_st = pivot("isST") if "isST" in long.columns else pd.DataFrame()
        if not is_st.empty:
            is_st = is_st.fillna(0).astype(bool)
        data = FactorData(
            hfq_close=close,
            hfq_open=pivot("hfq_open"),
            hfq_high=pivot("hfq_high"),
            hfq_low=pivot("hfq_low"),
            raw_close=pivot("close"),
            raw_open=pivot("open"),
            raw_high=pivot("high"),
            raw_low=pivot("low"),
            is_st=is_st,
            volume=pivot("volume"),
            amount=pivot("amount"),
            turnover_rate=pivot("turnover_rate"),
            pe_ttm=self._valuation_panel("pe_ttm", start, end),
            pb=self._valuation_panel("pb", start, end),
            roe=self._pit_financial_panel(symbols, "roe", end, close.index),
            profit_yoy=self._pit_financial_panel(symbols, "yoy_profit", end, close.index),
            industry=industry,
            circ_mv=circ_mv,
            margin_bal=self._margin_panel(start, end),
            limit_pool=self._limit_pool_frame(start, end),
            lhb_net=self._lhb_panel(start, end),
            main_net_flow=self._fund_flow_panel(start, end),
            concept_member=self._concept_frame(end),
        )
        data.extra.update(self._social_panels(symbols, start, end))
        return data

    def _build_meta(
        self,
        symbols: Sequence[str],
        start: date,
        end: date,
        *,
        long: pd.DataFrame | None = None,
        ctx: PipelineContext | None = None,
    ) -> pd.DataFrame:
        if long is None:
            long = self._load_long_prices(symbols, start, end, ctx=ctx)
        if long.empty:
            return pd.DataFrame()

        boards = {info.symbol: info.board for info in self._trading_symbols(end)}
        # A symbol delisted during this window still needs its historical board.
        missing_boards = sorted(set(symbols) - boards.keys())
        if missing_boards and self.conn is not None:
            with self.conn.cursor() as cur:
                cur.execute(
                    "SELECT symbol, board FROM stock WHERE symbol = ANY(%s)", (missing_boards,)
                )
                boards.update({str(symbol): str(board or "") for symbol, board in cur.fetchall()})
        frame = cast(
            pd.DataFrame,
            long[["date", "symbol", "close", "volume", "amount", "turnover_rate"]].copy(),
        )
        frame["pre_close"] = frame.groupby("symbol", sort=False)["close"].shift(1)
        frame["board"] = frame["symbol"].map(lambda value: boards.get(str(value), "")).fillna("")
        if "isST" in long.columns:
            is_st = cast(pd.Series, pd.to_numeric(long["isST"], errors="coerce"))
            frame["is_st"] = is_st.fillna(0) != 0
        else:
            frame["is_st"] = False

        status = self._status_frame(start, end)
        if not status.empty:
            merged = frame.merge(
                status, on=["date", "symbol"], how="left", suffixes=("", "_status")
            )
            frame["is_st"] = merged["is_st_status"].fillna(merged["is_st"]).astype(bool)
            frame["tradestatus"] = merged["tradestatus"].fillna(1)
        else:
            frame["tradestatus"] = 1

        symbol_text = frame["symbol"].astype(str)
        ratio = pd.Series(np.where(frame["is_st"], 0.05, 0.10), index=frame.index, dtype=float)
        ratio.loc[symbol_text.str.startswith(_GROWTH_PREFIXES)] = 0.20
        suffix = symbol_text.str.extract(r"^[^.]*\.(.*)$", expand=False).fillna("")
        ratio.loc[suffix.str.upper().eq("BJ")] = 0.30
        prev = cast(pd.Series, pd.to_numeric(frame["pre_close"], errors="coerce"))
        close = cast(pd.Series, pd.to_numeric(frame["close"], errors="coerce"))
        frame["limit_up"] = close >= (prev * (1 + ratio)).round(2) - 0.001
        frame["limit_down"] = close <= (prev * (1 - ratio)).round(2) + 0.001
        frame.loc[prev.isna(), ["limit_up", "limit_down"]] = False

        # 门禁（票 56）：换手率越出小数口径时 circ_mv 会静默差 100 倍，市值过滤就
        # 会无理由淘汰标的。宁可在这里炸，不出榜——修复入口 scripts/repair_turnover_units。
        violations = find_ceiling_violations(frame)
        if not violations.empty:
            sample = "、".join(sorted({str(value) for value in violations["symbol"].unique()})[:5])
            raise ValueError(
                f"日线 turnover_rate 不在小数口径 [0,1]：{len(violations)} 行"
                f"（{violations['symbol'].nunique()} 只，如 {sample}）"
            )

        frame["circ_mv"] = self._circulating_mv(frame)

        industry = self._industry_panel(symbols, start, end)
        if not industry.empty:
            stacked = cast(pd.Series, industry.stack())
            ind_long = stacked.rename("industry").to_frame()
            ind_long.index.names = ["date", "symbol"]
            ind_map = ind_long.reset_index()
            frame = frame.merge(ind_map, on=["date", "symbol"], how="left")
        else:
            frame["industry"] = np.nan

        financial = self._financial_meta(end)
        if not financial.empty:
            frame = merge_financial_history(frame, financial)
        else:
            frame["roe"] = np.nan
            frame["debt_ratio"] = np.nan

        frame["trade_date"] = frame["date"]
        columns = [
            "board",
            "is_st",
            "tradestatus",
            "limit_up",
            "limit_down",
            "circ_mv",
            "industry",
            "roe",
            "debt_ratio",
        ]
        meta = frame.set_index(["trade_date", "symbol"])[columns]
        return cast(pd.DataFrame, meta.sort_index())

    def _load_panels(
        self,
        config: StrategyConfig,
        start: date,
        end: date,
        *,
        cache: dict[tuple[str, date, date], pd.DataFrame] | None = None,
        versions: dict[str, int] | None = None,
        historical: bool = False,
    ) -> dict[str, pd.DataFrame]:
        constraints = list(config.filters.factor_min) + list(config.filters.factor_max)
        required = list(dict.fromkeys([*config.factor_names, *constraints]))
        panels: dict[str, pd.DataFrame] = {}
        for name in required:
            version = (versions or {}).get(name)
            versioned = version is not None and version > 1
            key = (f"{name}@{version}" if versioned else name, start, end)
            if cache is not None and key in cache:
                panels[name] = cache[key].copy()
                continue
            if version is not None and version > 1:
                if historical:
                    coverage = require_full_coverage(
                        self.conn,
                        factor_name=name,
                        version=version,
                        protocol_start=start,
                        protocol_end=end,
                    )
                    if not coverage.expected_days:
                        raise ValueError(f"因子 {name} v{version} 区间缺少交易日历")
                frame = read_panel(
                    self.conn,
                    factor_name=name,
                    version=version,
                    date_from=start,
                    date_to=end,
                    data_dir=self.data_dir,
                )
                if not historical and pd.Timestamp(end) not in frame.index:
                    raise ValueError(f"因子 {name} v{version} 缺少 {end} 截面")
            else:
                frame = load_factor_values(self.data_dir, name, start=start, end=end)
            if frame.empty:
                raise ValueError(f"因子 {name} 在 {start}~{end} 无落盘值")
            if cache is not None:
                cache[key] = frame
                frame = frame.copy()
            panels[name] = frame
        return panels

    def _board_map(self, symbols: Iterable[str]) -> dict[str, str]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT symbol, board FROM stock WHERE symbol = ANY(%s)",
                (list(symbols),),
            )
            return {str(row[0]): str(row[1] or "") for row in cur.fetchall()}

    def _status_frame(self, start: date, end: date) -> pd.DataFrame:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT symbol, trade_date, tradestatus, is_st
                FROM stock_status
                WHERE trade_date BETWEEN %s AND %s
                """,
                (start, end),
            )
            rows = cur.fetchall()
        if not rows:
            return pd.DataFrame()
        frame = pd.DataFrame(
            rows, columns=pd.Index(["symbol", "date", "tradestatus", "is_st_status"])
        )
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        frame["symbol"] = frame["symbol"].astype(str)
        return frame

    def _valuation_panel(self, column: str, start: date, end: date) -> pd.DataFrame:
        sql = f"""
                SELECT trade_date, symbol, {column}
                FROM daily_valuation
                WHERE trade_date BETWEEN %s AND %s
                """
        with self.conn.cursor() as cur:
            cur.execute(cast(Any, sql), (start, end))
            rows = cur.fetchall()
        return _pivot_rows(rows, "trade_date", "symbol", column)

    def _pit_financial_panel(
        self,
        symbols: Sequence[str],
        column: str,
        end: date,
        index: pd.Index,
    ) -> pd.DataFrame:
        """PIT 财务面板：取每票 <= end 的公告值，前向填充到交易日。"""
        if not symbols or len(index) == 0:
            return pd.DataFrame()
        sql_column = "roe" if column == "roe" else "yoy_profit"
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT DISTINCT ON (avail_date, symbol)
                       avail_date, symbol, {sql_column}
                FROM (
                    SELECT *, max(report_period) OVER (
                        PARTITION BY symbol ORDER BY avail_date
                    ) AS latest_period
                    FROM financial_report WHERE avail_date <= %s AND symbol = ANY(%s)
                ) AS history
                WHERE report_period = latest_period
                ORDER BY avail_date, symbol, report_period DESC
                """,
                (end, list(symbols)),
            )
            rows = cur.fetchall()
        panel = _pivot_rows(rows, "avail_date", "symbol", column)
        if panel.empty:
            return panel
        # Keep disclosures before the first session and on non-trading days.
        return cast(pd.DataFrame, panel.reindex(panel.index.union(index)).ffill().reindex(index))

    def _financial_meta(self, trade_date: date) -> pd.DataFrame:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (symbol, avail_date)
                       symbol, avail_date, roe, total_liab, total_assets
                FROM (
                    SELECT *, max(report_period) OVER (
                        PARTITION BY symbol ORDER BY avail_date
                    ) AS latest_period
                    FROM financial_report WHERE avail_date <= %s
                ) AS history
                WHERE report_period = latest_period
                ORDER BY symbol, avail_date, report_period DESC
                """,
                (trade_date,),
            )
            rows = cur.fetchall()
        if not rows:
            return pd.DataFrame()
        frame = pd.DataFrame(
            rows, columns=pd.Index(["symbol", "avail_date", "roe", "total_liab", "total_assets"])
        )
        assets = cast(pd.Series, pd.to_numeric(frame["total_assets"], errors="coerce"))
        liab = cast(pd.Series, pd.to_numeric(frame["total_liab"], errors="coerce"))
        frame["debt_ratio"] = (liab / assets.replace(0, np.nan)).astype(float)
        frame["roe"] = pd.to_numeric(frame["roe"], errors="coerce")
        frame["symbol"] = frame["symbol"].astype(str)
        return cast(pd.DataFrame, frame[["symbol", "avail_date", "roe", "debt_ratio"]])

    def _margin_panel(self, start: date, end: date) -> pd.DataFrame:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT trade_date, symbol, margin_bal
                FROM margin_trading_detail
                WHERE trade_date BETWEEN %s AND %s
                """,
                (start, end),
            )
            rows = cur.fetchall()
        return _pivot_rows(rows, "trade_date", "symbol", "margin_bal")

    def _lhb_panel(self, start: date, end: date) -> pd.DataFrame:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT trade_date, symbol, " + LHB_NET_AMOUNT_SQL + " AS net_amount "
                "FROM top_traders "
                "WHERE trade_date BETWEEN %s AND %s "
                "GROUP BY trade_date, symbol",
                (start, end),
            )
            rows = cur.fetchall()
        return _pivot_rows(rows, "trade_date", "symbol", "net_amount")

    def _fund_flow_panel(self, start: date, end: date) -> pd.DataFrame:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT trade_date, symbol, main_net_amount
                FROM fund_flow
                WHERE trade_date BETWEEN %s AND %s
                """,
                (start, end),
            )
            rows = cur.fetchall()
        return _pivot_rows(rows, "trade_date", "symbol", "main_net_amount")

    def _limit_pool_frame(self, start: date, end: date) -> pd.DataFrame:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT trade_date, symbol, pool_type, consec_boards,
                       seal_amount, seal_rate, circ_mv
                FROM limit_pool
                WHERE trade_date BETWEEN %s AND %s
                """,
                (start, end),
            )
            rows = cur.fetchall()
        if not rows:
            return pd.DataFrame()
        frame = pd.DataFrame(
            rows,
            columns=pd.Index(
                [
                    "trade_date",
                    "symbol",
                    "pool_type",
                    "consec_boards",
                    "seal_amount",
                    "seal_rate",
                    "circ_mv",
                ]
            ),
        )
        frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.date
        frame["symbol"] = frame["symbol"].astype(str)
        return frame

    def _concept_frame(self, end: date) -> pd.DataFrame:
        """概念成分历史快照（<= end），供板块因子按 as-of 使用。"""
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT snap_date, concept_name, symbol
                FROM concept_member
                WHERE snap_date <= %s
                ORDER BY snap_date, concept_name, symbol
                """,
                (end,),
            )
            rows = cur.fetchall()
        if not rows:
            return pd.DataFrame()
        frame = pd.DataFrame(rows, columns=pd.Index(["snap_date", "concept_name", "symbol"]))
        frame["snap_date"] = pd.to_datetime(frame["snap_date"]).dt.date
        frame["concept_name"] = frame["concept_name"].astype(str)
        frame["symbol"] = frame["symbol"].astype(str)
        return frame

    def _industry_panel(self, symbols: Sequence[str], start: date, end: date) -> pd.DataFrame:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                -- 因子侧沿用一级行业口径（parent_name），避免分组过碎影响中性化
                SELECT symbol, COALESCE(parent_name, sw_name) AS sw_name, effective_date
                FROM sw_industry_map
                WHERE symbol = ANY(%s) AND effective_date <= %s
                ORDER BY symbol, effective_date
                """,
                (list(symbols), end),
            )
            rows = cur.fetchall()
        if not rows:
            return pd.DataFrame()
        mapping = pd.DataFrame(rows, columns=pd.Index(["symbol", "industry", "effective_date"]))
        mapping["symbol"] = mapping["symbol"].astype(str)
        mapping["effective_date"] = pd.to_datetime(mapping["effective_date"]).astype(
            "datetime64[ns]"
        )

        dates = pd.date_range(start, end, freq="B")
        grid = pd.MultiIndex.from_product(
            [dates, sorted(mapping["symbol"].unique())], names=["date", "symbol"]
        ).to_frame(index=False)
        merged = pd.merge_asof(
            grid.sort_values(["date", "symbol"]),
            mapping.sort_values(["effective_date", "symbol"]),
            left_on="date",
            right_on="effective_date",
            by="symbol",
            direction="backward",
        )
        if merged.empty:
            return pd.DataFrame()
        future = merged["effective_date"] > merged["date"]
        if bool(future.fillna(False).any()):
            raise ValueError("行业映射出现未来生效日期，拒绝使用前视数据")
        panel = merged.pivot(index="date", columns="symbol", values="industry")
        panel.index = pd.Index([ts.date() for ts in panel.index])
        return cast(pd.DataFrame, panel)

    def _industry_version(self, end: date) -> str | None:
        """区间内用到的行业映射版本（最近生效日），用于回测快照留痕。"""
        if self.conn is None or not hasattr(self.conn, "cursor"):
            return None
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT max(effective_date) FROM sw_industry_map WHERE effective_date <= %s",
                (end,),
            )
            row = cur.fetchone()
        return row[0].isoformat() if row and row[0] is not None else None

    @staticmethod
    def _circ_mv_panel(long: pd.DataFrame) -> pd.DataFrame:
        """流通市值（亿元）近似：成交额 / 换手率。"""
        amount = cast(pd.Series, pd.to_numeric(long["amount"], errors="coerce"))
        turnover = cast(pd.Series, pd.to_numeric(long["turnover_rate"], errors="coerce"))
        frame = long.assign(circ_mv=amount / turnover.replace(0, np.nan) / 1e8)
        return cast(
            pd.DataFrame,
            frame.pivot(index="date", columns="symbol", values="circ_mv").sort_index(),
        )

    @staticmethod
    def _circulating_mv(frame: pd.DataFrame) -> pd.Series:
        amount = cast(pd.Series, pd.to_numeric(frame["amount"], errors="coerce"))
        turnover = cast(pd.Series, pd.to_numeric(frame["turnover_rate"], errors="coerce"))
        return cast(pd.Series, amount / turnover.replace(0, np.nan) / 1e8)

    @staticmethod
    def _limit_ratio(symbol: str, is_st: bool) -> float:
        code, _, suffix = symbol.partition(".")
        if suffix.upper() == "BJ":
            return 0.30
        if code.startswith(_GROWTH_PREFIXES):
            return 0.20
        return 0.05 if is_st else 0.10

    # ---- 快照 ----

    def _write_snapshot(self, ctx: PipelineContext) -> Path:
        rows: list[dict[str, Any]] = []
        for strategy_id, generated in ctx.signals.items():
            name = ctx.strategy_names.get(strategy_id, str(strategy_id))
            for signal in generated:
                rows.append(
                    {
                        "strategy_id": strategy_id,
                        "strategy_name": name,
                        "trade_date": ctx.trade_date,
                        "symbol": signal.symbol,
                        "rank": signal.rank,
                        "score": signal.score,
                        "weight": signal.weight,
                        "reason_codes": json.dumps(signal.reason_codes, ensure_ascii=False),
                        "factor_contributions": json.dumps(
                            jsonable(signal.factor_contributions), ensure_ascii=False
                        ),
                    }
                )
        frame = pd.DataFrame(rows, columns=_SNAPSHOT_SCHEMA)
        path = self.data_dir / "snapshots" / "signals" / f"{ctx.trade_date.isoformat()}.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        frame.to_parquet(tmp, index=False)
        os.replace(tmp, path)

        summary_path = path.with_suffix(".json")
        summary = {
            "trade_date": ctx.trade_date.isoformat(),
            "data_snapshot_date": ctx.data_snapshot_date.isoformat(),
            "signals": {name: len(sigs) for name, sigs in _named(ctx).items()},
        }
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return path


def _named(ctx: PipelineContext) -> dict[str, list[Signal]]:
    return {
        ctx.strategy_names.get(strategy_id, str(strategy_id)): generated
        for strategy_id, generated in ctx.signals.items()
    }


def _as_date_value(value: Any) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _factor_data_hash(data: FactorData) -> str:
    """因子输入快照哈希：拼接各非空输入面板的字节级哈希。"""
    parts = [
        f"{name}:{compute_dataframe_hash(frame)}"
        for name, frame in vars(data).items()
        if isinstance(frame, pd.DataFrame) and not frame.empty
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def merge_financial_history(frame: pd.DataFrame, financial: pd.DataFrame) -> pd.DataFrame:
    """Match each symbol to its last visible disclosure without changing the session order."""
    left = frame.assign(_asof=pd.to_datetime(frame["date"]), _row=np.arange(len(frame)))
    right = financial.assign(_asof=pd.to_datetime(financial["avail_date"]))
    joined = pd.merge_asof(
        left.sort_values("_asof"),
        right.drop(columns="avail_date").sort_values("_asof"),
        by="symbol",
        on="_asof",
        direction="backward",
    )
    return joined.sort_values("_row").drop(columns=["_row", "_asof"]).reset_index(drop=True)


def to_hfq_bars(long: pd.DataFrame) -> pd.DataFrame:
    """把长表行情转为后复权 OHLC 口径（open/close 等列使用 hfq_*）。

    后复权以样本首日为锚点，不随加载窗口末端漂移；qfq 禁入回测输入。
    """
    if long.empty:
        return long
    required = {"hfq_open", "hfq_high", "hfq_low", "hfq_close"}
    missing = required - set(long.columns)
    if missing:
        raise ValueError(f"行情缺少后复权列 {sorted(missing)}")
    bars = long.copy()
    # The daily store uses lots. Backtest order quantities and impact use shares.
    if "volume" in bars and long.attrs.get("volume_unit") != "shares":
        bars["volume"] = cast(pd.Series, pd.to_numeric(bars["volume"], errors="coerce")) * 100
        bars.attrs["volume_unit"] = "shares"
    if "raw_open" not in bars.columns:
        for column in ("open", "high", "low", "close"):
            if column in bars.columns:
                bars[f"raw_{column}"] = bars[column]
    for column in ("open", "high", "low", "close"):
        bars[column] = bars[f"hfq_{column}"]
    return bars


def _pivot_rows(
    rows: Sequence[Sequence[Any]],
    date_column: str,
    symbol_column: str,
    value_column: str,
) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame(rows, columns=pd.Index([date_column, symbol_column, value_column]))
    frame[date_column] = pd.to_datetime(frame[date_column]).dt.date
    frame[symbol_column] = frame[symbol_column].astype(str)
    frame[value_column] = pd.to_numeric(frame[value_column], errors="coerce")
    return cast(
        pd.DataFrame,
        frame.pivot(index=date_column, columns=symbol_column, values=value_column).sort_index(),
    )


__all__ = ["DefaultBackend", "to_hfq_bars"]
