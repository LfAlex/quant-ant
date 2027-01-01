"""API 仓储层：PgRepository 封装现有 store/diagnostics/回测模块。

路由只依赖 Repository 协议，测试用 FakeRepository 注入，避免依赖真实 PG。
"""

from __future__ import annotations

import importlib
import json
import random
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, LiteralString, Protocol, cast

import pandas as pd
from psycopg.connection import Connection
from psycopg.errors import ForeignKeyViolation, UniqueViolation
from psycopg.rows import dict_row

from quant.api.review_cache import review_cached, review_version
from quant.backtest import cost_snapshot
from quant.backtest.cost_budget import cost_budget
from quant.backtest.hit_tracking import hit_rate_summary, hit_rate_timeseries
from quant.backtest.market_rules import load_rule_book
from quant.backtest.strategy_runner import (
    BacktestCancelled,
    StrategyRunSettings,
    run_strategy_backtest,
)
from quant.brief import build_daily_brief
from quant.core.config import get_settings
from quant.core.db import connect, require_row
from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.data.adjust import AdjustModeForbidden
from quant.data.calendar import latest_trade_date as _calendar_latest_trade_date
from quant.data.events import load_events
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.lhb_scope import scope_lhb_rows
from quant.data.minute_store import create_minute_store
from quant.data.news.store import load_news
from quant.data.store import read_daily
from quant.data.symbol_search import SymbolIndex, load_alias_file
from quant.data_correction import get_correction_history
from quant.experiment import record_backtest_experiment
from quant.factor.diagnostics import load_diagnostics
from quant.factor.lifecycle import lifecycle_payload as _lifecycle_payload
from quant.factor.registry import (
    FactorSpec,
    get_factor_by_name,
    get_factor_spec,
)
from quant.kline_career import (
    CAREER_BANKRUPTCY_THRESHOLD,
    CAREER_INITIAL_BALANCE,
    CAREER_WINDFALL_THRESHOLD,
    settle_career,
)
from quant.kline_training import (
    TrainingConflict,
    TrainingError,
    TrainingPeriod,
    TrainingSession,
    create_minute_snapshot,
    create_snapshot,
)
from quant.lineage import FactorLineage, get_factor_lineage
from quant.llm.review import load_feedback as _llm_feedback
from quant.llm.store import (
    load_analyses as _llm_analyses,
)
from quant.llm.store import (
    load_analysis as _llm_analysis,
)
from quant.llm.store import (
    load_analysis_by_id as _llm_analysis_by_id,
)
from quant.llm.store import (
    load_claim_checks as _llm_claim_checks,
)
from quant.llm.store import (
    load_outcome_checks as _llm_outcome_checks,
)
from quant.market_review import (
    limit_up_review as _limit_up_review,
)
from quant.market_review import (
    market_overview as _market_overview,
)
from quant.market_review import (
    market_volume as _market_volume,
)
from quant.market_review import (
    sentiment_review as _sentiment_review,
)
from quant.market_review import (
    stock_lhb_history as _stock_lhb_history,
)
from quant.market_review import (
    top_traders_review as _top_traders_review,
)
from quant.market_review import (
    volume_review as _volume_review,
)
from quant.notify.router import NotifyRouter
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.freshness import filters_unavailable, pipeline_steps
from quant.pipeline.reasons import market_summary
from quant.reporting.decision import decision_history, load_decision
from quant.reporting.report import build_report
from quant.stock_detail import StockDetailService
from quant.strategy.config import SavedStrategy, StrategyConfig
from quant.strategy.confirm import confirm_payload
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.feasibility import FeasibilityGate, require_feasible
from quant.strategy.origin import factor_origin_payload, strategy_origin_payload
from quant.strategy.store import (
    ANY_OWNER,
    StoredStrategy,
    clone_strategy,
    delete_strategy,
    get_signal_hits,
    get_signals,
    get_strategy,
    get_strategy_by_name,
    list_strategies,
    save_strategy_config,
    set_strategy_status,
)
from quant.tasks.service import TaskService
from quant.tca import aggregate_records, load_tca_records
from quant.watchlist import (
    build_watchlist as _build_watchlist,
)
from quant.watchlist import (
    load_symbol_table as _load_symbol_table,
)
from quant.watchlist import (
    resolve_import as _resolve_import,
)
from quant.watchlist import (
    resolve_symbol as _resolve_symbol,
)
from quant.watchlist.store import (
    add_item as _watchlist_add_item,
)
from quant.watchlist.store import (
    add_many as _watchlist_add_many,
)
from quant.watchlist.store import (
    create_group as _watchlist_create_group,
)
from quant.watchlist.store import (
    delete_group as _watchlist_delete_group,
)
from quant.watchlist.store import (
    list_groups as _watchlist_groups,
)
from quant.watchlist.store import (
    membership as _watchlist_membership,
)
from quant.watchlist.store import (
    remove_item as _watchlist_remove_item,
)
from quant.watchlist.store import (
    rename_group as _watchlist_rename_group,
)


class RepositoryError(Exception):
    """仓储层业务异常基类。"""


class NotFound(RepositoryError):
    """资源不存在（路由映射 404）。"""


class Conflict(RepositoryError):
    """状态冲突（路由映射 409）。"""


class Repository(Protocol):
    """API 数据访问协议。"""

    def health(self) -> dict[str, Any]: ...

    def list_industries(self) -> list[str]: ...

    def list_strategies(
        self,
        status: str | None = None,
        owner_id: int | None = None,
        *,
        origin: str | None = None,
        last_editor: str | None = None,
        has_ai_factor: bool | None = None,
    ) -> list[dict[str, Any]]: ...

    def strategy_library(self) -> dict[str, Any]: ...

    def get_strategy(self, strategy_id: int, owner_id: int | None = None) -> dict[str, Any]: ...

    def create_strategy(
        self, data: Mapping[str, Any], status: str = "draft", owner_id: int | None = None
    ) -> dict[str, Any]: ...

    def save_strategy(
        self,
        strategy_id: int,
        data: Mapping[str, Any],
        status: str | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]: ...

    def clone_strategy(
        self, strategy_id: int, new_name: str, status: str = "draft", owner_id: int | None = None
    ) -> dict[str, Any]: ...

    def update_strategy_status(
        self, strategy_id: int, status: str, owner_id: int | None = None
    ) -> dict[str, Any]: ...

    def delete_strategy(self, strategy_id: int, owner_id: int | None = None) -> None: ...

    def signals(
        self,
        strategy_id: int | None,
        trade_date: date | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]: ...

    def hit_tracking(
        self,
        strategy_id: int,
        start: date | None = None,
        end: date | None = None,
    ) -> dict[str, Any]: ...

    def confirm(
        self,
        trade_date: date,
        strategy_id: int | None = None,
    ) -> dict[str, Any]: ...

    def factors(
        self, category: str | None = None, q: str | None = None, origin: str | None = None
    ) -> list[dict[str, Any]]: ...

    def create_factor(self, data: Mapping[str, Any]) -> dict[str, Any]: ...

    def update_factor(self, factor_id: int, data: Mapping[str, Any]) -> dict[str, Any]: ...

    def delete_factor(self, factor_id: int) -> None: ...

    def factor_registry(self, category: str | None = None) -> dict[str, Any]: ...

    def factor_ic(self, identifier: str) -> dict[str, Any]: ...

    def factor_lifecycle(
        self,
        factor_name: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]: ...

    def list_backtest_runs(
        self, strategy_id: int | None = None, limit: int = 50, owner_id: int | None = None
    ) -> list[dict[str, Any]]: ...

    def submit_backtest(
        self,
        strategy_id: int,
        overrides: Mapping[str, Any] | None = None,
        *,
        parent_task_id: int | None = None,
        existing_task_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]: ...

    def backtest_report(self, run_id: int, owner_id: int | None = None) -> dict[str, Any]: ...

    def replay(self, trade_date: date) -> dict[str, Any]: ...

    def latest_trade_date(self) -> date: ...

    def latest_data_trade_date(self) -> date: ...

    def limit_up_review(self, trade_date: date) -> dict[str, Any]: ...

    def top_traders_review(self, trade_date: date) -> dict[str, Any]: ...

    def volume_review(self, trade_date: date) -> dict[str, Any]: ...

    def sentiment_review(self, trade_date: date) -> dict[str, Any]: ...

    def market_overview(self, trade_date: date) -> dict[str, Any]: ...

    def market_volume(self, start: date, end: date) -> dict[str, Any]: ...

    def report(self, kind: str, trade_date: date | None = None) -> dict[str, Any]: ...

    def decision(self, trade_date: date) -> dict[str, Any]: ...

    def decision_history(self, limit: int = 30) -> list[dict[str, Any]]: ...

    def news(
        self,
        symbol: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
    ) -> dict[str, Any]: ...

    def pipeline_runs(self, limit: int = 20) -> list[dict[str, Any]]: ...

    def pipeline_run(self, run_id: int) -> dict[str, Any]: ...

    def abandon_pipeline_run(self, run_id: int) -> dict[str, Any]: ...

    def stock_overview(self, symbol: str) -> dict[str, Any]: ...

    def stock_lhb_history(self, symbol: str, limit: int = 20) -> dict[str, Any]: ...

    def stock_kline(
        self,
        symbol: str,
        period: Literal["day", "week", "month", "year", "1", "5", "10", "15", "30", "60"] = "day",
        adjust: Literal["qfq", "hfq", "raw"] = "qfq",
        limit: int = 250,
        start: date | None = None,
        end: date | None = None,
        ma_windows: tuple[int, ...] | None = None,
    ) -> dict[str, Any]: ...

    def stock_realtime_bars(
        self,
        symbol: str,
        snapshots: list[dict[str, Any]],
        period: Literal["day", "week", "month"],
        adjust: Literal["qfq", "hfq", "raw"],
        ma_windows: tuple[int, ...] | None = None,
    ) -> dict[str, Any]: ...

    def stock_intraday(self, symbol: str, day: date | None = None) -> dict[str, Any]: ...

    def stock_chips(
        self, symbol: str, window: int = 120, end: date | None = None
    ) -> dict[str, Any]: ...

    def stock_fund_flow(self, symbol: str, limit: int = 120) -> dict[str, Any]: ...

    def stock_f10(self, symbol: str, limit: int = 12) -> dict[str, Any]: ...

    def search_symbols(
        self,
        query: str,
        *,
        limit: int = 20,
        board: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def watchlist(
        self,
        trade_date: date | None = None,
        group_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]: ...

    def watchlist_add(
        self,
        symbol: str,
        note: str | None = None,
        group_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]: ...

    def watchlist_remove(
        self,
        symbol: str,
        group_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]: ...

    def watchlist_import(
        self,
        text: str,
        group_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]: ...

    def get_kline_training_career(self, owner_key: str = "local") -> dict[str, Any]: ...

    def create_kline_training(
        self,
        period: Literal["day", "week", "month"] = "day",
        total_bars: Literal[60, 90, 150] = 150,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str = "local",
    ) -> dict[str, Any]: ...

    def list_kline_training(
        self,
        status: Literal["active", "finished"] | None = None,
        limit: int = 50,
        owner_key: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def get_kline_training(
        self,
        session_id: str,
        period: TrainingPeriod | None = None,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]: ...

    def get_kline_training_bars(
        self,
        session_id: str,
        cursor: int,
        direction: Literal["before", "after"],
        limit: int,
        period: TrainingPeriod | None = None,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]: ...

    def get_kline_training_chips(
        self,
        session_id: str,
        period: TrainingPeriod,
        cursor: int,
        window: int = 120,
        owner_key: str | None = None,
    ) -> dict[str, Any]: ...

    def act_kline_training(
        self,
        session_id: str,
        action: Literal["buy", "sell", "hold"],
        expected_revision: int,
        period: TrainingPeriod | None = None,
        position: Literal["full", "half", "third", "quarter"] = "full",
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]: ...

    def finish_kline_training(
        self,
        session_id: str,
        expected_revision: int,
        period: TrainingPeriod | None = None,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]: ...

    def get_stock_drawings(
        self,
        symbol: str,
        period: str,
        adjust: str,
        owner_key: str = "local",
    ) -> list[dict[str, Any]]: ...

    def save_stock_drawings(
        self,
        symbol: str,
        period: str,
        adjust: str,
        drawings: list[dict[str, Any]],
        owner_key: str = "local",
    ) -> list[dict[str, Any]]: ...

    def get_kline_training_drawings(
        self,
        session_id: str,
        period: str,
        owner_key: str = "local",
    ) -> list[dict[str, Any]]: ...

    def save_kline_training_drawings(
        self,
        session_id: str,
        period: str,
        drawings: list[dict[str, Any]],
        owner_key: str = "local",
    ) -> list[dict[str, Any]]: ...

    def reports_index(self, limit: int = 12) -> list[dict[str, Any]]: ...

    def llm_analyses(self, trade_date: date) -> list[dict[str, Any]]: ...

    def llm_analysis(self, trade_date: date, symbol: str) -> dict[str, Any]: ...

    def llm_analysis_checks(self, analysis_id: int) -> dict[str, Any]: ...

    def tca_summary(
        self,
        start: date | None = None,
        end: date | None = None,
        source: str | None = None,
        period: str = "daily",
    ) -> dict[str, Any]: ...

    def lineage(self, strategy_id: int, owner_id: int | None = None) -> dict[str, Any]: ...

    def replay_lineage(
        self,
        strategy_id: int,
        data_snapshot_date: date | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]: ...

    def corrections(
        self,
        factor_name: str | None = None,
        start: date | None = None,
        end: date | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...

    def paper_portfolios(self, owner_id: int | None = None) -> list[dict[str, Any]]: ...

    def paper_portfolio_detail(
        self,
        portfolio_id: int,
        owner_id: int | None = None,
    ) -> dict[str, Any]: ...

    def paper_portfolio_symbol_trades(
        self,
        portfolio_id: int,
        symbol: str,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]: ...

    def paper_portfolio_trades(
        self,
        portfolio_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]: ...

    def rebuild_paper_portfolios(self, trade_date: date | None = None) -> dict[str, Any]: ...

    def strategy_health(self, owner_id: int | None = None) -> list[dict[str, Any]]: ...

    def evaluate_strategy_health(self) -> dict[str, Any]: ...

    def walk_forward_runs(
        self,
        *,
        strategy_id: int | None = None,
        limit: int = 50,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]: ...

    def walk_forward_run(self, wf_id: int, owner_id: int | None = None) -> dict[str, Any]: ...

    def alerts(
        self,
        *,
        kind: str | None = None,
        severity: str | None = None,
        unread: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]: ...

    def mark_alert_read(self, alert_id: int) -> dict[str, Any]: ...

    def mark_all_alerts_read(self) -> dict[str, Any]: ...

    def daily_brief(self, today: date | None = None) -> dict[str, Any]: ...

    def data_quality(self, today: date | None = None) -> dict[str, Any]: ...

    def alert_rules(self) -> list[dict[str, Any]]: ...

    def set_alert_rule(self, rule_key: str, enabled: bool) -> dict[str, Any]: ...

    def run_alert_rules(
        self, today: date | None = None, router: NotifyRouter | None = None
    ) -> dict[str, Any]: ...

    def alert_subscriptions(self) -> dict[str, list[str]]: ...

    def set_alert_subscription(
        self, kind: str, channels: list[str], available: list[str]
    ) -> dict[str, list[str]]: ...


# 最近这么多局训练过的股票不再进候选池：分钟缓存覆盖通常只够一个窗口，
# 重复入选必然拿到完全相同的股票与日期段。缓存补充也只面向未训练股票。
_TRAINED_EXCLUSION_SESSIONS = 200


class PgRepository:
    """PG + Parquet 实现。"""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        *,
        connect_fn: Callable[[], Connection] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else Path(get_settings().data_dir)
        self._connect = connect_fn or connect
        self.task_service = TaskService(connect_fn=self._connect)
        self._symbol_index: SymbolIndex | None = None
        self._symbol_index_at = 0.0
        self._symbol_index_lock = threading.Lock()
        self.symbol_index_ttl = 600.0

    @contextmanager
    def _connection(self) -> Iterator[Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _feasibility_gate(self, conn: Connection) -> FeasibilityGate:
        """阈值可满足性门禁（票 53）：读落库因子值 + 当日行情截面实测。"""
        from quant.pipeline.feasibility import FeasibilityChecker

        return FeasibilityChecker(conn, data_dir=self.data_dir).check

    # ---- 健康检查 ----

    def recover_interrupted_backtests(self) -> int:
        """收口遗留回测运行记录，可恢复任务交由 TaskService 统一处理。"""
        with self._connection() as conn, conn.cursor() as cur:
            run_ids: list[int] = []
            if self.task_service.available(conn):
                cur.execute(
                    """
                    UPDATE backtest_run b SET status = 'cancelled', metrics = %s,
                      error = '服务重启，回测已取消'
                    FROM task_run t
                    WHERE b.status = 'running' AND t.source_type = 'backtest_run'
                      AND t.source_id = b.run_id::text
                      AND (t.status = 'cancelling' OR t.cancel_requested_at IS NOT NULL)
                    RETURNING b.run_id
                    """,
                    (json.dumps({"error": "服务重启，回测已取消"}),),
                )
                run_ids.extend(int(row[0]) for row in cur.fetchall())
            error = "RuntimeError: 服务重启，回测中断"
            cur.execute(
                "UPDATE backtest_run SET status = 'failed', metrics = %s, error = %s "
                "WHERE status = 'running' RETURNING run_id",
                (json.dumps({"error": error}), error),
            )
            run_ids.extend(int(row[0]) for row in cur.fetchall())
            return len(run_ids)

    def recover_interrupted_pipeline_runs(self) -> int:
        """取消意图在重启后仍然生效；可恢复运行由执行器按日 upsert。"""
        with self._connection() as conn, conn.cursor() as cur:
            if not self.task_service.available(conn):
                return 0
            cur.execute(
                """
                UPDATE pipeline_run p
                SET status = 'cancelled', finished_at = now(),
                    error = COALESCE(p.error, '服务重启前已请求取消')
                FROM task_run t
                WHERE p.status = 'running' AND t.source_type = 'pipeline_run'
                  AND t.source_id = p.run_id::text
                  AND (t.status = 'cancelling' OR t.cancel_requested_at IS NOT NULL)
                RETURNING p.run_id
                """
            )
            return len(cur.fetchall())

    def health(self) -> dict[str, Any]:
        info: dict[str, Any] = {"data_dir": str(self.data_dir)}
        try:
            with self._connection() as conn, conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        except Exception as exc:  # noqa: BLE001 - 健康检查需吞掉异常并降级
            info.update(
                {
                    "status": "degraded",
                    "database": "error",
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
            return info
        info.update({"status": "ok", "database": "ok"})
        return info

    # ---- 策略 ----

    def list_strategies(
        self,
        status: str | None = None,
        owner_id: int | None = None,
        *,
        origin: str | None = None,
        last_editor: str | None = None,
        has_ai_factor: bool | None = None,
    ) -> list[dict[str, Any]]:
        with self._connection() as conn:
            stored = list_strategies(conn, status=status, owner=owner_id or ANY_OWNER)
            ai_names = _ai_factor_names(conn)
        rows = [_strategy_summary(item, ai_names) for item in stored]
        if origin is not None:
            rows = [row for row in rows if row["origin"] == origin]
        if last_editor is not None:
            rows = [row for row in rows if row["last_editor"] == last_editor]
        if has_ai_factor is not None:
            rows = [row for row in rows if row["has_ai_factor"] is has_ai_factor]
        return rows

    def strategy_library(self) -> dict[str, Any]:
        from quant.strategy.library import build_library_payload

        with self._connection() as conn:
            stored = list_strategies(conn, status=None, owner=ANY_OWNER)
            ai_names = _ai_factor_names(conn)
        strategies = [_strategy_summary(item, ai_names) for item in stored]
        runs = self.list_backtest_runs(limit=500)
        return build_library_payload(strategies, runs)

    def get_strategy(
        self,
        strategy_id: int,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            stored = get_strategy(conn, strategy_id)
            ai_names = _ai_factor_names(conn)
        if stored is None or (owner_id is not None and stored.owner_id != owner_id):
            raise NotFound(f"策略 {strategy_id} 不存在")
        return _strategy_detail(stored, ai_names)

    def create_strategy(
        self,
        data: Mapping[str, Any],
        status: str = "draft",
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            name = str(data.get("name") or "").strip()
            if name and get_strategy_by_name(conn, name, owner=owner_id) is not None:
                raise Conflict(f"策略名 {name!r} 已存在，请改名或克隆已有策略")
            config = StrategyConfig.from_dict(data, known_factors=self._active_factor_names(conn))
            if status == "active":
                require_feasible(
                    [self._feasibility_gate(conn)(config, None)],
                    action=f"安装 {config.name}",
                )
            saved = save_strategy_config(
                conn,
                config,
                data_snapshot_date=date.today(),
                status=status,
                owner_id=owner_id,
            )
        return _saved_strategy(saved)

    def save_strategy(
        self,
        strategy_id: int,
        data: Mapping[str, Any],
        status: str | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            config = StrategyConfig.from_dict(data, known_factors=self._active_factor_names(conn))
            existing = get_strategy(conn, strategy_id)
            if existing is None or (owner_id is not None and existing.owner_id != owner_id):
                raise NotFound(f"策略 {strategy_id} 不存在")
            if config.name != existing.name:
                raise Conflict(
                    f"保存时不允许改策略名：现有 {existing.name!r}，提交 {config.name!r}"
                )
            target_status = status or existing.status
            # 阈值组合全市场无交集 ⇒ 拒绝（ThresholdInfeasible → 400），不允许「激活了但永远空榜」
            gate = self._feasibility_gate(conn) if target_status == "active" else None
            if gate is not None:
                require_feasible(
                    [gate(config, None)],
                    action=f"保存并激活 {config.name}",
                )
            saved = save_strategy_config(
                conn,
                config,
                data_snapshot_date=date.today(),
                status=target_status,
                owner_id=existing.owner_id,
            )
            if target_status != existing.status:
                set_strategy_status(conn, saved.strategy_id, target_status)
            updated = get_strategy(conn, saved.strategy_id)
            ai_names = _ai_factor_names(conn)
        if updated is None:
            raise NotFound(f"策略 {strategy_id} 保存后读取失败")
        return _strategy_detail(updated, ai_names)

    def clone_strategy(
        self,
        strategy_id: int,
        new_name: str,
        status: str = "draft",
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            source = get_strategy(conn, strategy_id)
            if source is None or (owner_id is not None and source.owner_id != owner_id):
                raise NotFound(f"策略 {strategy_id} 不存在")
            name = str(new_name or "").strip()
            if get_strategy_by_name(conn, name, owner=source.owner_id) is not None:
                raise Conflict(f"策略名 {name!r} 已存在，请换一个名字")
            saved = clone_strategy(conn, strategy_id, name, status=status)
        return _saved_strategy(saved)

    def _active_factor_names(self, conn: Connection) -> set[str]:
        """策略可引用的因子：以数据库注册表（active）为准，而非代码包扫描。

        人工因子也在同一张表里，页面能选到就必须能保存；已退役因子不被新配置引用。
        """
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM factor_registry WHERE status = 'active'")
            return {str(row[0]) for row in cur.fetchall()}

    def active_factor_names(self) -> set[str]:
        with self._connection() as conn:
            return self._active_factor_names(conn)

    def resolve_strategy_version(self, strategy_id: int, owner_id: int | None = None) -> int:
        """任务/定时回测执行时按名字解析当前 active 版本。

        定义里只存了创建时的 strategy_id，保存新版本会生成新 id；
        不解析就会永远回测旧版本。没有 active 版本时退回传入的 id。
        """
        with self._connection() as conn:
            stored = get_strategy(conn, strategy_id)
            if stored is None or (owner_id is not None and stored.owner_id != owner_id):
                raise NotFound(f"策略 {strategy_id} 不存在")
            if stored.status == "active":
                return strategy_id
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT strategy_id FROM strategy_config "
                    "WHERE name = %s AND status = 'active' "
                    "AND owner_id IS NOT DISTINCT FROM %s "
                    "ORDER BY version DESC LIMIT 1",
                    (stored.name, stored.owner_id),
                )
                row = cur.fetchone()
        return int(row[0]) if row else strategy_id

    def update_strategy_status(
        self,
        strategy_id: int,
        status: str,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            stored = get_strategy(conn, strategy_id)
            if stored is None or (owner_id is not None and stored.owner_id != owner_id):
                raise NotFound(f"策略 {strategy_id} 不存在")
            gate = self._feasibility_gate(conn) if status == "active" else None
            if not set_strategy_status(conn, strategy_id, status, feasibility=gate):
                raise NotFound(f"策略 {strategy_id} 不存在")
            updated = get_strategy(conn, strategy_id)
            ai_names = _ai_factor_names(conn)
        if updated is None:
            raise NotFound(f"策略 {strategy_id} 状态更新后读取失败")
        return _strategy_detail(updated, ai_names)

    def delete_strategy(self, strategy_id: int, owner_id: int | None = None) -> None:
        with self._connection() as conn:
            stored = get_strategy(conn, strategy_id)
            if stored is None or (owner_id is not None and stored.owner_id != owner_id):
                raise NotFound(f"策略 {strategy_id} 不存在")
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT EXISTS (
                      SELECT 1 FROM task_definition WHERE params ->> 'strategy_id' = %s
                    ) OR EXISTS (
                      SELECT 1 FROM task_run
                      WHERE kind = 'strategy_backtest' AND params ->> 'strategy_id' = %s
                        AND status IN ('queued', 'running', 'cancelling')
                    )
                    """,
                    (str(strategy_id), str(strategy_id)),
                )
                if bool(require_row(cur.fetchone())[0]):
                    raise Conflict(f"策略 {strategy_id} 仍被任务配置或活动回测引用，不能删除")
            try:
                deleted = delete_strategy(conn, strategy_id)
            except ForeignKeyViolation as exc:
                raise Conflict(f"策略 {strategy_id} 已有研究历史，只能停用，不能删除") from exc
        if not deleted:
            raise NotFound(f"策略 {strategy_id} 不存在")

    # ---- 榜单 ----

    def signals(
        self,
        strategy_id: int | None,
        trade_date: date | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            if strategy_id is None:
                day = trade_date or _latest_data_trade_date(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT symbol, name, board FROM stock ORDER BY symbol")
                    stocks = cur.fetchall()
                    concepts = {}
                    if _has_table(conn, "concept_member"):
                        cur.execute(
                            """
                            SELECT symbol, array_agg(concept_name ORDER BY concept_name)
                            FROM concept_member
                            WHERE snap_date = (SELECT max(snap_date) FROM concept_member)
                            GROUP BY symbol
                            """
                        )
                        concepts = {row[0]: list(row[1] or []) for row in cur.fetchall()}
                    flows = {}
                    if _has_table(conn, "fund_flow"):
                        cur.execute(
                            "SELECT symbol, main_net_amount FROM fund_flow WHERE trade_date = %s",
                            (day,),
                        )
                        flows = {row[0]: row[1] for row in cur.fetchall()}
                return jsonable(
                    {
                        "strategy_id": None,
                        "strategy_name": None,
                        "trade_date": day.isoformat(),
                        "signals": [
                            {
                                "rank": None,
                                "symbol": symbol,
                                "name": name,
                                "board": board,
                                "concepts": concepts.get(symbol, []),
                                "main_net_amount": flows.get(symbol),
                                "score": None,
                                "weight": None,
                                "reason_codes": [],
                                "factor_contributions": {},
                                "hit": None,
                            }
                            for symbol, name, board in stocks
                        ],
                        "market_summary": market_summary(conn, day),
                        "filter_unavailable": [],
                    }
                )
            stored = get_strategy(conn, strategy_id)
            if stored is None or (owner_id is not None and stored.owner_id != owner_id):
                raise NotFound(f"策略 {strategy_id} 不存在")
            if trade_date is None:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT max(trade_date) FROM strategy_signal WHERE strategy_id = %s",
                        (strategy_id,),
                    )
                    row = cur.fetchone()
                trade_date = row[0] if row and row[0] is not None else None
            if trade_date is None:
                return {
                    "strategy_id": strategy_id,
                    "strategy_name": stored.name,
                    "trade_date": None,
                    "signals": [],
                    "market_summary": {},
                    "filter_unavailable": [],
                }
            signals = get_signals(conn, strategy_id, trade_date)
            hits = get_signal_hits(conn, strategy_id, trade_date)
            market = market_summary(conn, trade_date)
            unavailable = filters_unavailable(pipeline_steps(conn, trade_date))
            skipped = unavailable.get(stored.name) or unavailable.get(stored.config.name) or []
            names = self._stock_names(conn, [signal.symbol for signal in signals])
        items: list[dict[str, Any]] = []
        for signal in signals:
            items.append(
                {
                    "rank": signal.rank,
                    "symbol": signal.symbol,
                    "name": names.get(signal.symbol, ""),
                    "score": signal.score,
                    "weight": signal.weight,
                    "reason_codes": signal.reason_codes,
                    "factor_contributions": signal.factor_contributions,
                    "hit": hits.get(signal.symbol),
                }
            )
        return jsonable(
            {
                "strategy_id": strategy_id,
                "strategy_name": stored.name,
                "trade_date": trade_date.isoformat(),
                "signals": items,
                "market_summary": market,
                "filter_unavailable": list(skipped),
            }
        )

    def hit_tracking(
        self,
        strategy_id: int,
        start: date | None = None,
        end: date | None = None,
    ) -> dict[str, Any]:
        summary = hit_rate_summary(self.data_dir, strategy_id=strategy_id, start=start, end=end)
        timeseries = hit_rate_timeseries(
            self.data_dir, strategy_id=strategy_id, start=start, end=end
        )
        return {
            "strategy_id": strategy_id,
            "summary": _records(summary),
            "timeseries": _records(timeseries),
        }

    # ---- 次日确认 ----

    def confirm(
        self,
        trade_date: date,
        strategy_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            return confirm_payload(conn, trade_date, strategy_id)

    # ---- 因子 ----

    def factors(
        self,
        category: str | None = None,
        q: str | None = None,
        origin: str | None = None,
    ) -> list[dict[str, Any]]:
        conditions: list[LiteralString] = []
        params: list[Any] = []
        if category:
            conditions.append("category = %s")
            params.append(category)
        if origin:
            conditions.append("source_type = %s")
            params.append(origin)
        search = q.strip().lower() if q else ""
        if search:
            conditions.append(
                "(POSITION(%s IN LOWER(name)) > 0 "
                "OR POSITION(%s IN LOWER(display_name)) > 0 "
                "OR POSITION(%s IN LOWER(description)) > 0)"
            )
            params.extend([search, search, search])
        sql = (
            "SELECT factor_id, name, category, func_name, params, preprocess, "
            "version, status, source_type, display_name, description, "
            "COALESCE(metadata, '{}'::jsonb) "
            "FROM factor_registry "
        )
        if conditions:
            sql += "WHERE " + " AND ".join(conditions) + " "
        sql += "ORDER BY name"
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
        return [_factor_row(row) for row in rows]

    def create_factor(self, data: Mapping[str, Any]) -> dict[str, Any]:
        name = _factor_name(data["name"])
        display_name = str(data["display_name"]).strip()
        description = str(data["description"]).strip()
        func_name = str(data["func_name"]).strip()
        _validate_factor_func(func_name)
        try:
            with self._connection() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO factor_registry
                      (name, display_name, description, category, func_name,
                       params, preprocess, status, source_type)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'manual')
                    RETURNING factor_id, name, category, func_name, params, preprocess,
                              version, status, source_type, display_name, description,
                              COALESCE(metadata, '{}'::jsonb)
                    """,
                    (
                        name,
                        display_name,
                        description,
                        data["category"],
                        func_name,
                        json.dumps(data.get("params") or {}),
                        json.dumps(data.get("preprocess") or []),
                        data.get("status", "active"),
                    ),
                )
                row = cur.fetchone()
        except UniqueViolation as exc:
            raise Conflict(f"因子名称 {name!r} 已存在") from exc
        if row is None:
            raise RepositoryError("因子创建失败")
        return _factor_row(row)

    def update_factor(self, factor_id: int, data: Mapping[str, Any]) -> dict[str, Any]:
        try:
            with self._connection() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT name, category, func_name, params, preprocess, version, status, "
                    "display_name, description FROM factor_registry "
                    "WHERE factor_id = %s FOR UPDATE",
                    (factor_id,),
                )
                current = cur.fetchone()
                if current is None:
                    raise NotFound(f"因子 {factor_id} 不存在")
                name = _factor_name(data.get("name", current[0]))
                category = str(data.get("category", current[1]))
                func_name = str(data.get("func_name", current[2])).strip()
                params = data.get("params", current[3])
                preprocess = data.get("preprocess", current[4])
                status = str(data.get("status", current[6]))
                display_name = str(data.get("display_name", current[7])).strip()
                description = str(data.get("description", current[8])).strip()
                _validate_factor_func(func_name)
                definition_changed = (
                    func_name != current[2] or params != current[3] or preprocess != current[4]
                )
                version = int(current[5]) + 1 if definition_changed else int(current[5])
                cur.execute(
                    """
                    UPDATE factor_registry
                    SET name = %s, category = %s, func_name = %s, params = %s,
                        preprocess = %s, version = %s, status = %s,
                        display_name = %s, description = %s
                    WHERE factor_id = %s
                    RETURNING factor_id, name, category, func_name, params, preprocess,
                              version, status, source_type, display_name, description,
                              COALESCE(metadata, '{}'::jsonb)
                    """,
                    (
                        name,
                        category,
                        func_name,
                        json.dumps(params),
                        json.dumps(preprocess),
                        version,
                        status,
                        display_name,
                        description,
                        factor_id,
                    ),
                )
                row = cur.fetchone()
        except UniqueViolation as exc:
            raise Conflict(f"因子名称 {name!r} 已存在") from exc
        if row is None:
            raise NotFound(f"因子 {factor_id} 不存在")
        return _factor_row(row)

    def delete_factor(self, factor_id: int) -> None:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM factor_registry WHERE factor_id = %s RETURNING factor_id",
                (factor_id,),
            )
            if cur.fetchone() is None:
                raise NotFound(f"因子 {factor_id} 不存在")

    def factor_registry(self, category: str | None = None) -> dict[str, Any]:
        rows = self.factors(category=category)
        return {
            "total": len(rows),
            "active": sum(1 for row in rows if row.get("status") == "active"),
            "factors": rows,
        }

    def factor_lifecycle(
        self,
        factor_name: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            return _lifecycle_payload(conn, factor_name=factor_name, limit=limit)

    def factor_ic(self, identifier: str) -> dict[str, Any]:
        with self._connection() as conn:
            if identifier.isdigit():
                spec = get_factor_spec(conn, int(identifier))
            else:
                spec = get_factor_by_name(conn, identifier)
            if spec is None:
                raise NotFound(f"因子 {identifier} 不存在")
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT factor_id, source_type FROM factor_registry WHERE name = %s",
                    (spec.name,),
                )
                row = cur.fetchone()
        factor_id = int(row[0]) if row else 0
        source_type = str(row[1]) if row else "system"
        diagnostics = load_diagnostics(self.data_dir, spec.name)
        plateau = diagnostics.get("parameter_plateau")
        if isinstance(plateau, Mapping):
            plateau = [dict(plateau)]
        elif not isinstance(plateau, list):
            plateau = []
        return {
            "factor": _factor_summary(factor_id, spec, source_type=source_type),
            "available": bool(diagnostics),
            "ic_stats": _records(diagnostics.get("ic_stats")),
            "decile_returns": _records(diagnostics.get("decile_returns")),
            "decile_returns_by_period": _records(diagnostics.get("decile_returns_by_period")),
            "decay_curve": _records(diagnostics.get("decay_curve")),
            "rolling_ic": _records(diagnostics.get("rolling_ic")),
            "rolling_ir": _records(diagnostics.get("rolling_ir")),
            "review_flags": _records(diagnostics.get("review_flags")),
            "parameter_plateau": jsonable(plateau),
        }

    # ---- 回测 ----

    def list_backtest_runs(
        self,
        strategy_id: int | None = None,
        limit: int = 50,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 500))
        sql = (
            "SELECT r.run_id, r.strategy_id, r.params, r.status, r.result_path, "
            "r.metrics, r.created_at, s.name, r.error "
            "FROM backtest_run r "
            "LEFT JOIN strategy_config s ON s.strategy_id = r.strategy_id "
        )
        clauses: list[LiteralString] = []
        params: list[Any] = []
        if strategy_id is not None:
            clauses.append("r.strategy_id = %s")
            params.append(strategy_id)
        if owner_id is not None:
            clauses.append("s.owner_id = %s")
            params.append(owner_id)
        if clauses:
            sql += "WHERE " + " AND ".join(clauses) + " "
        sql += "ORDER BY r.run_id DESC LIMIT %s"
        params.append(capped)
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(cast(Any, sql), tuple(params))
            rows = cur.fetchall()
        return [_backtest_row(row) for row in rows]

    def submit_backtest(
        self,
        strategy_id: int,
        overrides: Mapping[str, Any] | None = None,
        *,
        parent_task_id: int | None = None,
        existing_task_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        payload = dict(overrides or {})
        cost_source = payload.pop("cost_source_run_id", None)
        rebalance = str(payload.pop("rebalance", "monthly"))
        adjust = payload.pop("adjust", None)
        if adjust not in (None, "hfq"):
            raise AdjustModeForbidden("ADJUST_MODE_FORBIDDEN: 回测禁用前复权(qfq)，请使用 hfq")
        with self._connection() as conn:
            stored = get_strategy(conn, strategy_id)
            if stored is None or (owner_id is not None and stored.owner_id != owner_id):
                raise NotFound(f"策略 {strategy_id} 不存在")
            try:
                universe_index = _normalize_universe_index(payload)
                symbols = _normalize_backtest_scope(payload)
                if universe_index is not None and symbols is not None:
                    raise ValueError("universe_index 与 symbols 不能同时指定")
                settings = StrategyRunSettings.from_config(
                    stored.config,
                    start=_date_or_none(payload.pop("start", None)),
                    end=_date_or_none(payload.pop("end", None)),
                    **{key: value for key, value in payload.items() if value is not None},
                )
            except (TypeError, ValueError) as exc:
                raise ValueError(str(exc)) from exc
            if cost_source is not None:
                if any(payload.get(key) is not None for key in cost_snapshot.FIELDS):
                    raise ValueError("引用历史成本版本时不能覆盖成本参数")
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT params FROM backtest_run WHERE run_id=%s AND strategy_id=%s "
                        "AND status='done'",
                        (cost_source, strategy_id),
                    )
                    source = cur.fetchone()
                if not source:
                    raise ValueError("该策略版本没有对应的已完成回测")
                settings = cost_snapshot.restore(
                    settings, _mapping(source[0]).get("cost_model") or {}
                )
                rule_book = settings.rule_book
                assert rule_book is not None
            else:
                rule_book = load_rule_book(conn)
                settings = replace(settings, rule_book=rule_book)
            policy = get_settings()
            budget = cost_budget(
                settings,
                rule_book,
                stored.config.selection.top_n,
                rebalance,
                policy.backtest_cost_limit,
                strict=policy.backtest_cost_strict,
            )
            run_params = _run_params(
                settings,
                rebalance,
                symbols=symbols,
                universe_index=universe_index,
                rule_set_hash=rule_book.hash,
            )
            run_params["cost_budget"] = budget
            if cost_source is not None:
                run_params["cost_source_run_id"] = cost_source
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO backtest_run (strategy_id, params, status) "
                    "VALUES (%s, %s, 'running') RETURNING run_id",
                    (
                        strategy_id,
                        json.dumps(jsonable(run_params), ensure_ascii=False),
                    ),
                )
                row = cur.fetchone()
            run_id = int(row[0]) if row else -1
            task_id: int | None = existing_task_id
            if run_id >= 0 and self.task_service.available(conn):
                if existing_task_id is not None:
                    self.task_service.bind_source(existing_task_id, "backtest_run", run_id)
                    self.task_service.record_work_item(
                        existing_task_id,
                        f"strategy:{strategy_id}",
                        "backtest",
                        "running",
                        result={"run_id": run_id, "strategy_id": strategy_id},
                    )
                else:
                    task = self.task_service.create(
                        name=f"{stored.name} 回测",
                        kind="strategy_backtest",
                        status="running",
                        params={"strategy_id": strategy_id, **jsonable(run_params)},
                        source_type="backtest_run",
                        source_id=run_id,
                        parent_task_id=parent_task_id,
                        conn=conn,
                    )
                    task_id = int(task["task_id"])
                    self.task_service.record_work_item(
                        task_id,
                        f"strategy:{strategy_id}",
                        "backtest",
                        "running",
                        result={"run_id": run_id, "strategy_id": strategy_id},
                    )
        if run_id < 0:
            raise RuntimeError("backtest_run 插入未返回 run_id")
        thread_kwargs: dict[str, Any] = {"symbols": symbols}
        thread_kwargs["budget"] = budget
        if cost_source is not None:
            thread_kwargs["cost_source_run_id"] = cost_source
        if universe_index is not None:
            thread_kwargs["universe_index"] = universe_index
        thread = threading.Thread(
            target=self._execute_backtest,
            args=(run_id, strategy_id, settings, rebalance, task_id),
            kwargs=thread_kwargs,
            name=f"backtest-{run_id}",
            daemon=True,
        )
        thread.start()
        result = {"run_id": run_id, "status": "running"}
        if budget["exceeded"]:
            result["cost_budget"] = budget
        if task_id is not None:
            result["task_id"] = task_id
        return result

    def _execute_backtest(
        self,
        run_id: int,
        strategy_id: int,
        settings: StrategyRunSettings,
        rebalance: str,
        task_id: int | None = None,
        *,
        symbols: Sequence[str] | None = None,
        budget: dict[str, Any] | None = None,
        cost_source_run_id: int | None = None,
        universe_index: str | None = None,
    ) -> None:
        params = _run_params(settings, rebalance, symbols=symbols, universe_index=universe_index)
        if budget is not None:
            params["cost_budget"] = budget
        if cost_source_run_id is not None:
            params["cost_source_run_id"] = cost_source_run_id
        strategy_name: str | None = None
        try:
            with self._connection() as conn:
                stored = get_strategy(conn, strategy_id)
                if stored is None:
                    raise NotFound(f"策略 {strategy_id} 不存在")
                strategy_name = stored.name
                rule_book = settings.rule_book or load_rule_book(conn)
                params["rule_set_hash"] = rule_book.hash
                params["cost_model"] = cost_snapshot.freeze(settings, rule_book)
                backend = DefaultBackend(conn, self.data_dir)
                scope: dict[str, Any] = {}
                if symbols is not None:
                    scope["symbols"] = symbols
                if universe_index is not None:
                    scope["universe_index"] = universe_index
                versions = (getattr(stored, "lineage", None) or {}).get("factor_versions") or {}
                if any(v > 1 for v in versions.values()):
                    scope["factor_versions"] = versions
                    params["factor_versions"] = versions
                panels, meta, bars, benchmark = backend.backtest_inputs(
                    stored.config, settings.start, settings.end, **scope
                )
                _apply_universe_params(params, bars.attrs.get("universe"))
                strategy = ConfigurableStrategy(
                    stored.config,
                    factor_panels=panels,
                    meta=meta,
                )
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT count(*) FROM backtest_run "
                        "WHERE strategy_id = %s AND status = 'done'",
                        (strategy_id,),
                    )
                    prior_trials = int(require_row(cur.fetchone())[0])
            should_cancel: Callable[[], bool] | None = None
            on_progress: Callable[[int, int, str], None] | None = None
            if task_id is not None:
                should_cancel = lambda: self.task_service.should_cancel(task_id)  # noqa: E731

                def report_progress(current: int, total: int, message: str) -> None:
                    self.task_service.progress(
                        task_id,
                        current,
                        total=total,
                        message=message,
                    )

                on_progress = report_progress

            result = run_strategy_backtest(
                strategy,
                bars,
                benchmark,
                settings,
                rebalance=rebalance,
                should_cancel=should_cancel,
                on_progress=on_progress,
                rule_book=rule_book,
            )
            payload = cast(dict[str, Any], jsonable(result.to_dict()))
            payload["universe"] = bars.attrs.get("universe")
            payload["cost_model"] = params["cost_model"]
            n_trials = prior_trials + 1
            if n_trials >= 2:
                from quant.backtest.multiple_testing import dsr as deflated_sharpe_ratio

                metrics_payload = payload.setdefault("metrics", {})
                metrics_payload["dsr"] = deflated_sharpe_ratio(
                    result.daily_returns,
                    n_trials=n_trials,
                    risk_free_rate=settings.risk_free_rate,
                ).value
            payload["nav"] = [
                {
                    "date": cast(pd.Timestamp, pd.Timestamp(cast(Any, idx))).strftime("%Y-%m-%d"),
                    "value": float(value),
                }
                for idx, value in result.nav.items()
            ]
            payload["trades"] = cast(list[dict[str, Any]], jsonable(result.trades))
            path = self.data_dir / "backtests" / f"run_{run_id}.json"
            _write_json(path, payload)
        except BacktestCancelled as exc:
            error = {"error": str(exc)}
            self._finish_run(run_id, "cancelled", {}, error=error["error"])
            if task_id is not None:
                self.task_service.record_work_item(
                    task_id,
                    f"strategy:{strategy_id}",
                    "backtest",
                    "cancelled",
                    result={"run_id": run_id, "strategy_id": strategy_id},
                    error=str(exc),
                )
                self.task_service.cancelled(task_id, {"run_id": run_id})
            return
        except Exception as exc:  # noqa: BLE001 - 后台任务失败落库，不抛出线程
            logger.exception("回测 {} 失败：{}", run_id, exc)
            error = {"error": _error_summary(exc)}
            self._finish_run(
                run_id,
                "failed",
                {},
                error=error["error"],
                params=params,
                strategy_id=strategy_id,
                strategy_name=strategy_name,
            )
            if task_id is not None:
                self.task_service.record_work_item(
                    task_id,
                    f"strategy:{strategy_id}",
                    "backtest",
                    "failed",
                    result={"run_id": run_id, "strategy_id": strategy_id},
                    error=error["error"],
                )
                self.task_service.fail(task_id, error["error"])
            return
        metrics = cast(dict[str, Any], payload.get("metrics", {}))
        self._finish_run(
            run_id,
            "done",
            metrics,
            result_path=str(path),
            params=params,
            strategy_id=strategy_id,
            strategy_name=strategy_name,
        )
        if task_id is not None:
            result = {"run_id": run_id, "result_path": str(path), "metrics": metrics}
            self.task_service.record_work_item(
                task_id,
                f"strategy:{strategy_id}",
                "backtest",
                "succeeded",
                row_count=1,
                result={**result, "strategy_id": strategy_id},
            )
            self.task_service.succeed(task_id, result)

    def _finish_run(
        self,
        run_id: int,
        status: str,
        metrics: Mapping[str, Any],
        result_path: str | None = None,
        *,
        error: str | None = None,
        params: Mapping[str, Any] | None = None,
        strategy_id: int | None = None,
        strategy_name: str | None = None,
    ) -> None:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE backtest_run SET status = %s, metrics = %s, result_path = %s, "
                "error = %s WHERE run_id = %s",
                (
                    status,
                    json.dumps(jsonable(dict(metrics)), ensure_ascii=False),
                    result_path,
                    error,
                    run_id,
                ),
            )
        if params is None or strategy_id is None:
            return
        try:
            with self._connection() as conn:
                record_backtest_experiment(
                    conn,
                    run_id=run_id,
                    strategy_id=strategy_id,
                    strategy_name=strategy_name,
                    params=params,
                    status=status,
                    metrics=metrics,
                    result_path=result_path,
                )
        except Exception as exc:  # noqa: BLE001 - 登记失败不影响回测状态
            logger.error("回测 {} experiment_log 写入失败：{}", run_id, exc)

    def backtest_report(self, run_id: int, owner_id: int | None = None) -> dict[str, Any]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT r.run_id, r.strategy_id, r.params, r.status, r.result_path, "
                "r.metrics, r.created_at, s.name, r.error "
                "FROM backtest_run r "
                "LEFT JOIN strategy_config s ON s.strategy_id = r.strategy_id "
                "WHERE r.run_id = %s",
                (run_id,),
            )
            row = cur.fetchone()
        if row is None:
            raise NotFound(f"回测 {run_id} 不存在")
        run = _backtest_row(row)
        if owner_id is not None and int(run["strategy_id"]) != 0:
            with self._connection() as conn:
                stored = get_strategy(conn, int(run["strategy_id"]))
            if stored is None or stored.owner_id != owner_id:
                raise NotFound(f"回测 {run_id} 不存在")
        payload = _read_json(Path(run["result_path"])) if run.get("result_path") else {}
        metrics = cast(dict[str, Any], payload.get("metrics", run.get("metrics") or {}))
        validation = payload.get("validation")
        return {
            "run": run,
            "metrics": metrics,
            "nav": payload.get("nav", []),
            "trades": payload.get("trades", []),
            "exit_rules": payload.get("exit_rules"),
            "exit_reasons": payload.get("exit_reasons") or {},
            "symbol_stats": payload.get("symbol_stats") or [],
            "validation": validation if isinstance(validation, Mapping) else None,
        }

    # ---- 复盘 ----

    def list_industries(self) -> list[str]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT sw_name
                FROM sw_industry_map
                WHERE sw_name IS NOT NULL AND btrim(sw_name) <> ''
                ORDER BY sw_name
                """
            )
            return [str(row[0]) for row in cur.fetchall()]

    def latest_trade_date(self) -> date:
        with self._connection() as conn:
            return _latest_trade_date(conn)

    def latest_data_trade_date(self) -> date:
        with self._connection() as conn:
            return _latest_data_trade_date(conn)

    def replay(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            has_pool = _has_table(conn, "limit_pool")
            has_traders = _has_table(conn, "top_traders")
            market = (
                market_summary(conn, trade_date)
                if has_pool
                else {
                    "limit_up": 0,
                    "limit_break": 0,
                }
            )
            pool_rows: Sequence[Any] = []
            trader_rows: Sequence[Any] = []
            if has_pool:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT symbol, pool_type, first_time, last_time, open_count, "
                        "seal_amount, seal_rate, consec_boards, turnover_rate, amount, circ_mv "
                        "FROM limit_pool WHERE trade_date = %s ORDER BY pool_type, symbol",
                        (trade_date,),
                    )
                    pool_rows = cur.fetchall()
            if has_traders:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT symbol, reason, seat_name, buy_amount, sell_amount, net_amount "
                        "FROM top_traders WHERE trade_date = %s "
                        "ORDER BY net_amount DESC NULLS LAST LIMIT 200",
                        (trade_date,),
                    )
                    trader_rows = scope_lhb_rows(cur.fetchall(), group_idx=0, seat_idx=2)
        return jsonable(
            {
                "trade_date": trade_date.isoformat(),
                "market": market,
                "limit_pool": [
                    {
                        "symbol": row[0],
                        "pool_type": row[1],
                        "first_time": row[2],
                        "last_time": row[3],
                        "open_count": row[4],
                        "seal_amount": row[5],
                        "seal_rate": row[6],
                        "consec_boards": row[7],
                        "turnover_rate": row[8],
                        "amount": row[9],
                        "circ_mv": row[10],
                    }
                    for row in pool_rows
                ],
                "top_traders": [
                    {
                        "symbol": row[0],
                        "reason": row[1],
                        "seat_name": row[2],
                        "buy_amount": row[3],
                        "sell_amount": row[4],
                        "net_amount": row[5],
                    }
                    for row in trader_rows
                ],
            }
        )

    def limit_up_review(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            version = review_version(conn, trade_date)
            return review_cached(
                "limit_up",
                trade_date,
                version,
                lambda: _limit_up_review(conn, trade_date),
            )

    def top_traders_review(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            version = review_version(conn, trade_date)
            return review_cached(
                "top_traders",
                trade_date,
                version,
                lambda: _top_traders_review(conn, trade_date),
            )

    def volume_review(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            version = review_version(conn, trade_date)
            return review_cached(
                "volume",
                trade_date,
                version,
                lambda: _volume_review(conn, trade_date, self.data_dir),
            )

    def sentiment_review(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            version = review_version(conn, trade_date)
            return review_cached(
                "sentiment",
                trade_date,
                version,
                lambda: _sentiment_review(conn, trade_date, self.data_dir),
            )

    def stock_lhb_history(self, symbol: str, limit: int = 20) -> dict[str, Any]:
        with self._connection() as conn:
            return _stock_lhb_history(conn, symbol, limit=limit)

    def market_volume(self, start: date, end: date) -> dict[str, Any]:
        with self._connection() as conn:
            return _market_volume(conn, self.data_dir, start, end)

    def market_overview(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            return _market_overview(conn, trade_date, self.data_dir)

    # ---- 周报 / 月报 ----

    def report(self, kind: str, trade_date: date | None = None) -> dict[str, Any]:
        with self._connection() as conn:
            day = trade_date or _latest_trade_date(conn)
            return build_report(conn, self.data_dir, kind, day)

    # ---- 决策仪表盘 ----

    def decision(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            payload = load_decision(conn, trade_date)
        if payload is None:
            raise NotFound(f"{trade_date} 无决策仪表盘（先跑日终链路 decision 步）")
        return payload

    def decision_history(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._connection() as conn:
            return decision_history(conn, limit=limit)

    # ---- 新闻/公告（票 62）----

    def news(
        self,
        symbol: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            items = load_news(conn, symbol=symbol, since=since, until=until, limit=limit)
        return {"items": items, "count": len(items)}

    # ---- 日终运行记录（票 63）----

    def pipeline_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 100))
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT run_id, trade_date, data_snapshot_date, mode, status,
                       steps, error, started_at, finished_at
                FROM pipeline_run
                ORDER BY started_at DESC, run_id DESC
                LIMIT %s
                """,
                (capped,),
            )
            rows = cur.fetchall()
        return [_pipeline_run_row(row, with_steps=False) for row in rows]

    def pipeline_run(self, run_id: int) -> dict[str, Any]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT run_id, trade_date, data_snapshot_date, mode, status,
                       steps, error, started_at, finished_at
                FROM pipeline_run
                WHERE run_id = %s
                """,
                (int(run_id),),
            )
            row = cur.fetchone()
        if row is None:
            raise NotFound(f"运行 {run_id} 不存在")
        return _pipeline_run_row(row, with_steps=True)

    def abandon_pipeline_run(self, run_id: int) -> dict[str, Any]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT status FROM pipeline_run WHERE run_id = %s",
                (int(run_id),),
            )
            row = cur.fetchone()
            if row is None:
                raise NotFound(f"运行 {run_id} 不存在")
            if row[0] != "running":
                raise Conflict(f"运行 {run_id} 当前状态为 {row[0]}，只有 running 可 abandon")
            cur.execute(
                """
                UPDATE pipeline_run
                SET status = 'failed',
                    error = COALESCE(error || '; ', '') || 'abandoned（人工标记，未终止进程）',
                    finished_at = now()
                WHERE run_id = %s
                RETURNING run_id, trade_date, data_snapshot_date, mode, status,
                          steps, error, started_at, finished_at
                """,
                (int(run_id),),
            )
            updated = cur.fetchone()
        if updated is None:
            raise NotFound(f"运行 {run_id} 不存在")
        return _pipeline_run_row(updated, with_steps=False)

    # ---- K 线双盲训练 ----

    @staticmethod
    def _kline_training_session(
        conn: Connection,
        session_id: str,
        *,
        lock: bool = False,
        owner_key: str | None = None,
    ) -> TrainingSession:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT session_id, snapshot, config, status, current_index, revision,
                       cash, quantity, open_round_trip, closed_round_trips,
                       equity_curve, result, created_at, updated_at, finished_at, minute_cursor
                FROM kline_training_session
                WHERE session_id = %s
                  AND (%s::text IS NULL OR owner_key = %s)
                """
                + ("FOR UPDATE" if lock else ""),
                (session_id, owner_key, owner_key),
            )
            row = cur.fetchone()
            if row is None:
                raise NotFound(f"训练会话 {session_id} 不存在")
            cur.execute(
                """
                SELECT decision_index, revealed_index, action, price, quantity,
                       commission, stamp_tax, transfer_fee,
                       cash_after, quantity_after, equity_after, forced, price_source,
                       period, execution_index, action_seq, decision_minute_cursor,
                       execution_minute_cursor, revealed_minute_cursor
                FROM kline_training_action
                WHERE session_id = %s
                ORDER BY action_id
                """,
                (session_id,),
            )
            action_rows = cur.fetchall()
        actions = [
            {
                "decision_index": item[0],
                "revealed_index": item[1],
                "seq": item[1] + 1,
                "action": item[2],
                "price": float(item[3]) if item[3] is not None else None,
                "quantity": item[4],
                "fees": {
                    "commission": float(item[5]),
                    "stamp_tax": float(item[6]),
                    "transfer_fee": float(item[7]),
                    "total": float(item[5] + item[6] + item[7]),
                },
                "cash_after": float(item[8]),
                "quantity_after": item[9],
                "equity_after": float(item[10]),
                "forced": item[11],
                "price_source": item[12],
                "period": item[13] or row[1].get("period", row[2].get("period", "day")),
                "execution_index": item[14] if item[14] is not None else item[1],
                "action_seq": item[15],
                "decision_minute_cursor": item[16],
                "execution_minute_cursor": item[17],
                "revealed_minute_cursor": item[18],
            }
            for item in action_rows
        ]
        return TrainingSession(
            session_id=str(row[0]),
            snapshot=row[1],
            config=row[2],
            status=row[3],
            current_index=row[4],
            revision=row[5],
            cash=row[6],
            quantity=row[7],
            open_round_trip=row[8],
            closed_round_trips=row[9],
            equity_curve=row[10],
            result=row[11],
            created_at=row[12],
            updated_at=row[13],
            finished_at=row[14],
            minute_cursor=row[15],
            actions=actions,
        )

    @staticmethod
    def _save_kline_training_session(conn: Connection, session: TrainingSession) -> None:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE kline_training_session
                SET status = %s, current_index = %s, minute_cursor = %s,
                    revision = %s, cash = %s, quantity = %s, open_round_trip = %s::jsonb,
                    closed_round_trips = %s::jsonb, equity_curve = %s::jsonb,
                    result = %s::jsonb, updated_at = %s, finished_at = %s
                WHERE session_id = %s
                """,
                (
                    session.status,
                    session.current_index,
                    session.minute_cursor,
                    session.revision,
                    session.cash,
                    session.quantity,
                    json.dumps(session.open_round_trip) if session.open_round_trip else None,
                    json.dumps(session.closed_round_trips),
                    json.dumps(session.equity_curve),
                    json.dumps(session.result) if session.result is not None else None,
                    session.updated_at,
                    session.finished_at,
                    session.session_id,
                ),
            )
            for record in session.actions:
                fees = record["fees"]
                cur.execute(
                    """
                    INSERT INTO kline_training_action (
                      session_id, action_seq, decision_index, revealed_index, action,
                      price, quantity, commission, stamp_tax, transfer_fee, total_fee,
                      cash_after, quantity_after, equity_after, forced, price_source,
                      period, execution_index, decision_minute_cursor,
                      execution_minute_cursor, revealed_minute_cursor
                    ) VALUES (
                      %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      %s, %s, %s, %s, %s, %s, %s
                    )
                    ON CONFLICT (session_id, action_seq) DO NOTHING
                    """,
                    (
                        session.session_id,
                        record["action_seq"],
                        record["decision_index"],
                        record["revealed_index"],
                        record["action"],
                        record["price"],
                        record["quantity"],
                        fees["commission"],
                        fees["stamp_tax"],
                        fees["transfer_fee"],
                        fees["total"],
                        record["cash_after"],
                        record["quantity_after"],
                        record["equity_after"],
                        record.get("forced", False),
                        record.get("price_source"),
                        record.get("period", session.period),
                        record.get("execution_index", record["revealed_index"]),
                        record.get("decision_minute_cursor"),
                        record.get("execution_minute_cursor"),
                        record.get("revealed_minute_cursor"),
                    ),
                )

    @staticmethod
    def _kline_training_settlement(conn: Connection, session_id: str) -> dict[str, Any] | None:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT settlement_id, session_id, cycle_no, training_return_pct,
                       balance_before, settled_balance, balance_after, reset_reason, settled_at
                FROM kline_training_career_settlement
                WHERE session_id = %s
                """,
                (session_id,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return {
            "settlement_id": row[0],
            "session_id": str(row[1]),
            "cycle_no": row[2],
            "training_return_pct": float(row[3]),
            "balance_before": float(row[4]),
            "settled_balance": float(row[5]),
            "balance_after": float(row[6]),
            "reset_reason": row[7],
            "settled_at": row[8].isoformat(),
        }

    def _with_kline_training_settlement(
        self, conn: Connection, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if payload["status"] == "finished":
            settlement = self._kline_training_settlement(conn, payload["session_id"])
            if settlement is not None:
                payload["career_settlement"] = settlement
        return payload

    def get_kline_training_career(self, owner_key: str = "local") -> dict[str, Any]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT balance, cycle_no, loss_count, bankruptcy_count, windfall_count, updated_at
                FROM kline_training_career_account
                WHERE owner_key = %s
                """,
                (owner_key,),
            )
            row = cur.fetchone()
        if row is None:
            raise RepositoryError("生涯账户尚未初始化，请先执行数据库迁移")
        return {
            "balance": float(row[0]),
            "cycle_no": row[1],
            "loss_count": row[2],
            "bankruptcy_count": row[3],
            "windfall_count": row[4],
            "initial_balance": float(CAREER_INITIAL_BALANCE),
            "bankruptcy_threshold": float(CAREER_BANKRUPTCY_THRESHOLD),
            "windfall_threshold": float(CAREER_WINDFALL_THRESHOLD),
            "updated_at": row[5].isoformat(),
        }

    def _settle_kline_training_career(
        self, conn: Connection, session: TrainingSession
    ) -> dict[str, Any]:
        if session.status != "finished" or session.result is None:
            raise RepositoryError("只有已结束训练可以结算生涯账户")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT owner_key FROM kline_training_session WHERE session_id = %s",
                (session.session_id,),
            )
            owner_key = require_row(cur.fetchone())[0]
            cur.execute(
                "INSERT INTO kline_training_career_account (owner_key) VALUES (%s) "
                "ON CONFLICT (owner_key) DO NOTHING",
                (owner_key,),
            )
            cur.execute(
                "SELECT balance, cycle_no FROM kline_training_career_account "
                "WHERE owner_key = %s FOR UPDATE",
                (owner_key,),
            )
            account_row = cur.fetchone()
            balance_before, cycle_no = require_row(account_row)
        existing = self._kline_training_settlement(conn, session.session_id)
        if existing is not None:
            return existing

        settlement = settle_career(balance_before, session.result["training_return_pct"])
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE kline_training_career_account
                SET balance = %s,
                    cycle_no = cycle_no + %s,
                    loss_count = loss_count + %s,
                    bankruptcy_count = bankruptcy_count + %s,
                    windfall_count = windfall_count + %s,
                    updated_at = now()
                WHERE owner_key = %s
                """,
                (
                    settlement.balance_after,
                    int(settlement.reset_reason is not None),
                    int(settlement.is_loss),
                    int(settlement.reset_reason == "bankruptcy"),
                    int(settlement.reset_reason == "windfall"),
                    owner_key,
                ),
            )
            cur.execute(
                """
                INSERT INTO kline_training_career_settlement (
                  session_id, owner_key, cycle_no, training_return_pct,
                  balance_before, settled_balance, balance_after, reset_reason
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    session.session_id,
                    owner_key,
                    cycle_no,
                    settlement.training_return_pct,
                    settlement.balance_before,
                    settlement.settled_balance,
                    settlement.balance_after,
                    settlement.reset_reason,
                ),
            )
        result = self._kline_training_settlement(conn, session.session_id)
        if result is None:
            raise RepositoryError("生涯账户结算记录写入失败")
        return result

    def create_kline_training(
        self,
        period: Literal["day", "week", "month"] = "day",
        total_bars: Literal[60, 90, 150] = 150,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str = "local",
    ) -> dict[str, Any]:
        started_at = time.perf_counter()
        # 先快速检查并准备外部数据；生涯行锁只在最终创建时持有。
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT session_id FROM kline_training_session "
                "WHERE owner_key = %s AND status = 'active' LIMIT 1",
                (owner_key,),
            )
            if cur.fetchone() is not None:
                raise Conflict("存在未完成训练，请先继续并结算，再开始新训练")
            cur.execute("SELECT symbol, name FROM stock ORDER BY random() LIMIT 50")
            candidates = cur.fetchall()
            # 生涯余额用于过滤「开局就买不起 1 手」的窗口，不必等创建锁。
            cur.execute(
                "SELECT balance FROM kline_training_career_account WHERE owner_key = %s",
                (owner_key,),
            )
            balance_row = cur.fetchone()
            starting_balance = Decimal(str(balance_row[0])) if balance_row else None

        snapshot: dict[str, Any] | None = None
        adapter: BaostockAdapter | None = None
        cache_hits = 0
        external_requests = 0
        store = create_minute_store(get_settings(), data_dir=self.data_dir)
        # 已缓存分钟的股票优先，且训练窗口落在缓存区间内可直接命中、免下载。
        # 候选随机 50 只命中缓存的概率很低，因此按缓存覆盖反向取全部已准备股票。
        coverage: dict[str, tuple[date, date]] = {}
        cached_candidates: list[tuple[str, str]] = []
        coverage_of = getattr(store, "coverage", None)
        if callable(coverage_of):
            try:
                coverage = (
                    cast(Callable[[None], dict[str, tuple[date, date]]], coverage_of)(None) or {}
                )
            except Exception as exc:  # noqa: BLE001 - 覆盖查询失败退回随机候选
                logger.warning("分钟缓存覆盖查询失败，按随机候选准备：{}", exc)
                coverage = {}
        if coverage:
            with self._connection() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT symbol, name FROM stock WHERE symbol = ANY(%s)",
                    (list(coverage),),
                )
                cached_candidates = list(cur.fetchall())
            random.shuffle(cached_candidates)
        cached_symbols = {symbol for symbol, _name in cached_candidates}
        ordered = cached_candidates + [item for item in candidates if item[0] not in cached_symbols]
        # 一局用掉一只：最近训练过的股票直接从候选池移除，避免重复同一段历史。
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT snapshot->>'symbol' FROM ("
                "SELECT snapshot FROM kline_training_session "
                "ORDER BY created_at DESC, session_id LIMIT %s"
                ") recent",
                (_TRAINED_EXCLUSION_SESSIONS,),
            )
            trained_symbols = {row[0] for row in cur.fetchall() if row[0]}
        if trained_symbols:
            before = len(ordered)
            ordered = [item for item in ordered if item[0] not in trained_symbols]
            logger.info(
                "K线训练候选排除最近{}局已训练股票：{} 只",
                _TRAINED_EXCLUSION_SESSIONS,
                before - len(ordered),
            )
        try:
            with self._connection() as conn:
                for symbol, name in ordered:
                    raw = read_daily(self.data_dir, symbol)
                    if raw is None:
                        continue
                    try:
                        daily_snapshot = create_snapshot(
                            raw,
                            symbol,
                            name,
                            period=period,
                            total_bars=total_bars,
                            events=load_events(conn, symbol),
                            minute_coverage=coverage.get(symbol),
                            affordable_cash=starting_balance,
                        )
                        warmup_start = max(0, int(daily_snapshot["training_start"]) - 60)
                        start = datetime.fromisoformat(
                            daily_snapshot["all_bars"][warmup_start]["date"]
                        ).date()
                        end = datetime.fromisoformat(daily_snapshot["bars"][-1]["date"]).date()
                        try:
                            cached_minutes = store.read(symbol, start, end)
                            cached_snapshot = create_minute_snapshot(daily_snapshot, cached_minutes)
                        except (TrainingError, RuntimeError, ValueError):
                            pass
                        else:
                            snapshot = cached_snapshot
                            cache_hits += 1
                            break
                        if adapter is None:
                            adapter = BaostockAdapter()
                        external_requests += 1
                        minutes = adapter.fetch_minutes(symbol, start, end)
                        minute_snapshot = create_minute_snapshot(daily_snapshot, minutes)
                        store.write(minutes)
                        snapshot = minute_snapshot
                    except (TrainingError, RuntimeError, ValueError):
                        continue
                    break
        finally:
            try:
                if adapter is not None:
                    adapter.logout()
            finally:
                try:
                    store.close()
                finally:
                    logger.info(
                        "K线训练分钟数据准备：候选数={}，已缓存={}，缓存命中={}，外部请求数={}，"
                        "总耗时={:.3f}s",
                        len(candidates),
                        len(coverage),
                        cache_hits,
                        external_requests,
                        time.perf_counter() - started_at,
                    )
        if snapshot is None:
            if not ordered and trained_symbols:
                raise RepositoryError(
                    f"最近 {_TRAINED_EXCLUSION_SESSIONS} 局训练过的股票已从候选池移除，"
                    "且没有新的分钟缓存可补充；请先准备新的逐日完整 5 分钟历史"
                )
            balance_hint = (
                f"，当前生涯余额 {starting_balance:.2f} 元，仅推荐开局可买 1 手的股票"
                if starting_balance is not None
                else ""
            )
            raise RepositoryError(
                f"暂无可用于 {total_bars} 日训练的股票{balance_hint}，"
                "请准备足够日线及逐日完整、每天 48 根的真实 5 分钟历史"
            )

        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO kline_training_career_account (owner_key) VALUES (%s) "
                "ON CONFLICT (owner_key) DO NOTHING",
                (owner_key,),
            )
            cur.execute(
                "SELECT owner_key, balance FROM kline_training_career_account "
                "WHERE owner_key = %s FOR UPDATE",
                (owner_key,),
            )
            account_row = require_row(cur.fetchone())
            cur.execute(
                "SELECT session_id FROM kline_training_session "
                "WHERE owner_key = %s AND status = 'active' LIMIT 1",
                (owner_key,),
            )
            if cur.fetchone() is not None:
                raise Conflict("存在未完成训练，请先继续并结算，再开始新训练")
            session = TrainingSession.create(snapshot, initial_cash=account_row[1])
            cur.execute(
                """
                INSERT INTO kline_training_session (
                  session_id, owner_key, snapshot, config, current_index, minute_cursor, cash,
                  equity_curve, created_at, updated_at
                ) VALUES (%s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, %s::jsonb, %s, %s)
                """,
                (
                    session.session_id,
                    owner_key,
                    json.dumps(session.snapshot, ensure_ascii=False),
                    json.dumps(session.config),
                    session.current_index,
                    session.minute_cursor,
                    session.cash,
                    json.dumps(session.equity_curve),
                    session.created_at,
                    session.updated_at,
                ),
            )
        return session.to_response(period=period, ma_windows=ma_windows)

    def list_kline_training(
        self,
        status: Literal["active", "finished"] | None = None,
        limit: int = 50,
        owner_key: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._connection() as conn, conn.cursor() as cur:
            if status is None:
                cur.execute(
                    "SELECT session_id FROM kline_training_session "
                    "WHERE (%s::text IS NULL OR owner_key = %s) "
                    "ORDER BY created_at DESC, session_id LIMIT %s",
                    (owner_key, owner_key, limit),
                )
            else:
                cur.execute(
                    "SELECT session_id FROM kline_training_session "
                    "WHERE status = %s AND (%s::text IS NULL OR owner_key = %s) "
                    "ORDER BY created_at DESC, session_id LIMIT %s",
                    (status, owner_key, owner_key, limit),
                )
            ids = [str(row[0]) for row in cur.fetchall()]
            return [
                self._with_kline_training_settlement(
                    conn, self._kline_training_session(conn, item).summary()
                )
                for item in ids
            ]

    def get_kline_training(
        self,
        session_id: str,
        period: TrainingPeriod | None = None,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            payload = self._kline_training_session(
                conn,
                session_id,
                owner_key=owner_key,
            ).to_response(period=period, ma_windows=ma_windows)
            return self._with_kline_training_settlement(conn, payload)

    def get_kline_training_bars(
        self,
        session_id: str,
        cursor: int,
        direction: Literal["before", "after"],
        limit: int,
        period: TrainingPeriod | None = None,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            session = self._kline_training_session(conn, session_id, owner_key=owner_key)
            try:
                return session.bar_page(
                    cursor, direction, limit, period=period, ma_windows=ma_windows
                )
            except TrainingError as exc:
                raise RepositoryError(str(exc)) from exc

    def get_kline_training_chips(
        self,
        session_id: str,
        period: TrainingPeriod,
        cursor: int,
        window: int = 120,
        owner_key: str | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            session = self._kline_training_session(conn, session_id, owner_key=owner_key)
            try:
                return session.chip_distribution(period, cursor, window)
            except TrainingError as exc:
                raise RepositoryError(str(exc)) from exc

    def act_kline_training(
        self,
        session_id: str,
        action: Literal["buy", "sell", "hold"],
        expected_revision: int,
        period: TrainingPeriod | None = None,
        position: Literal["full", "half", "third", "quarter"] = "full",
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]:
        try:
            with self._connection() as conn:
                session = self._kline_training_session(
                    conn,
                    session_id,
                    lock=True,
                    owner_key=owner_key,
                )
                try:
                    session.apply_action(
                        action, expected_revision, period=period, position=position
                    )
                except TrainingConflict as exc:
                    raise Conflict(str(exc)) from exc
                self._save_kline_training_session(conn, session)
                if session.status == "finished":
                    self._settle_kline_training_career(conn, session)
                saved = self._kline_training_session(conn, session_id, owner_key=owner_key)
                return self._with_kline_training_settlement(
                    conn, saved.to_response(period=period, ma_windows=ma_windows)
                )
        except UniqueViolation as exc:
            raise Conflict("该操作已处理，请刷新训练进度") from exc

    def finish_kline_training(
        self,
        session_id: str,
        expected_revision: int,
        period: TrainingPeriod | None = None,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            session = self._kline_training_session(
                conn,
                session_id,
                lock=True,
                owner_key=owner_key,
            )
            try:
                session.finish(expected_revision)
            except TrainingConflict as exc:
                raise Conflict(str(exc)) from exc
            self._save_kline_training_session(conn, session)
            self._settle_kline_training_career(conn, session)
            saved = self._kline_training_session(conn, session_id, owner_key=owner_key)
            return self._with_kline_training_settlement(
                conn, saved.to_response(period=period, ma_windows=ma_windows)
            )

    # ---- K 线画线 ----

    @staticmethod
    def _kline_drawings(
        conn: Connection, owner_key: str, scope_type: str, scope_key: str
    ) -> list[dict[str, Any]]:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT drawings FROM kline_drawing "
                "WHERE owner_key = %s AND scope_type = %s AND scope_key = %s",
                (owner_key, scope_type, scope_key),
            )
            row = cur.fetchone()
        return list(row[0]) if row and row[0] else []

    @staticmethod
    def _save_kline_drawings(
        conn: Connection,
        owner_key: str,
        scope_type: str,
        scope_key: str,
        drawings: list[dict[str, Any]],
    ) -> None:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO kline_drawing (owner_key, scope_type, scope_key, drawings)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (owner_key, scope_type, scope_key)
                DO UPDATE SET drawings = EXCLUDED.drawings, updated_at = now()
                """,
                (owner_key, scope_type, scope_key, json.dumps(drawings, ensure_ascii=False)),
            )

    def get_stock_drawings(
        self,
        symbol: str,
        period: str,
        adjust: str,
        owner_key: str = "local",
    ) -> list[dict[str, Any]]:
        with self._connection() as conn:
            return self._kline_drawings(conn, owner_key, "stock", f"{symbol}|{period}|{adjust}")

    def save_stock_drawings(
        self,
        symbol: str,
        period: str,
        adjust: str,
        drawings: list[dict[str, Any]],
        owner_key: str = "local",
    ) -> list[dict[str, Any]]:
        with self._connection() as conn:
            self._save_kline_drawings(
                conn, owner_key, "stock", f"{symbol}|{period}|{adjust}", drawings
            )
        return drawings

    def get_kline_training_drawings(
        self,
        session_id: str,
        period: str,
        owner_key: str = "local",
    ) -> list[dict[str, Any]]:
        with self._connection() as conn:
            self._kline_training_session(conn, session_id, owner_key=owner_key)
            return self._kline_drawings(conn, owner_key, "training", f"{session_id}|{period}")

    def save_kline_training_drawings(
        self,
        session_id: str,
        period: str,
        drawings: list[dict[str, Any]],
        owner_key: str = "local",
    ) -> list[dict[str, Any]]:
        with self._connection() as conn:
            self._kline_training_session(conn, session_id, owner_key=owner_key)
            self._save_kline_drawings(
                conn, owner_key, "training", f"{session_id}|{period}", drawings
            )
        return drawings

    # ---- 个股行情 ----

    def stock_overview(self, symbol: str) -> dict[str, Any]:
        with self._connection() as conn:
            return StockDetailService(conn, self.data_dir).overview(symbol)

    def stock_kline(
        self,
        symbol: str,
        period: Literal["day", "week", "month", "year", "1", "5", "10", "15", "30", "60"] = "day",
        adjust: Literal["qfq", "hfq", "raw"] = "qfq",
        limit: int = 250,
        start: date | None = None,
        end: date | None = None,
        ma_windows: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            service = StockDetailService(conn, self.data_dir)
            if period in ("1", "5", "10", "15", "30", "60"):
                return service.minute_kline(
                    symbol,
                    period=period,
                    limit=limit,
                    start=start,
                    end=end,
                    ma_windows=ma_windows,
                )
            return service.kline(
                symbol, period, adjust, limit, start=start, end=end, ma_windows=ma_windows
            )

    def stock_realtime_bars(
        self,
        symbol: str,
        snapshots: list[dict[str, Any]],
        period: Literal["day", "week", "month"],
        adjust: Literal["qfq", "hfq", "raw"],
        ma_windows: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            return StockDetailService(conn, self.data_dir).realtime_bars(
                symbol, snapshots, period, adjust, ma_windows=ma_windows
            )

    def stock_intraday(self, symbol: str, day: date | None = None) -> dict[str, Any]:
        with self._connection() as conn:
            return StockDetailService(conn, self.data_dir).intraday(symbol, day)

    def stock_chips(
        self, symbol: str, window: int = 120, end: date | None = None
    ) -> dict[str, Any]:
        with self._connection() as conn:
            return StockDetailService(conn, self.data_dir).chips(symbol, window, end)

    def stock_fund_flow(self, symbol: str, limit: int = 120) -> dict[str, Any]:
        with self._connection() as conn:
            return StockDetailService(conn, self.data_dir).fund_flow(symbol, limit)

    def stock_f10(self, symbol: str, limit: int = 12) -> dict[str, Any]:
        with self._connection() as conn:
            return StockDetailService(conn, self.data_dir).f10(symbol, limit)

    # ---- 股票代码补全（票 63）----

    def search_symbols(
        self,
        query: str,
        *,
        limit: int = 20,
        board: str | None = None,
    ) -> list[dict[str, Any]]:
        index = self._symbol_index_cached()
        return [hit.to_dict() for hit in index.search(query, limit=limit, board=board)]

    def _symbol_index_cached(self) -> SymbolIndex:
        now = time.monotonic()
        with self._symbol_index_lock:
            if self._symbol_index is None or now - self._symbol_index_at > self.symbol_index_ttl:
                self._symbol_index = self._build_symbol_index()
                self._symbol_index_at = now
            return self._symbol_index

    def _build_symbol_index(self) -> SymbolIndex:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT symbol, name, board FROM stock ORDER BY symbol")
            rows = [{"symbol": row[0], "name": row[1], "board": row[2]} for row in cur.fetchall()]
        aliases = load_alias_file(self.data_dir / "symbol_alias.csv")
        logger.debug("股票补全索引重建：{} 只，别名 {}", len(rows), len(aliases))
        return SymbolIndex.from_sources(rows, aliases)

    # ---- 自选股（票 66）----

    def watchlist(
        self,
        trade_date: date | None = None,
        group_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            try:
                payload = _build_watchlist(
                    conn,
                    self.data_dir,
                    trade_date,
                    group_id=group_id,
                    owner_id=owner_id,
                )
            except ValueError as exc:
                raise NotFound(str(exc)) from exc
            payload["groups"] = _watchlist_groups(conn, owner_id)
            if "group_id" not in payload:
                payload["group_id"] = next(
                    group["group_id"] for group in payload["groups"] if group["is_default"]
                )
            return payload

    def watchlist_add(
        self,
        symbol: str,
        note: str | None = None,
        group_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            resolved = self._watch_symbol(conn, symbol)
            try:
                return _watchlist_add_item(conn, resolved, note, group_id, owner_id)
            except ValueError as exc:
                raise NotFound(str(exc)) from exc

    def watchlist_remove(
        self,
        symbol: str,
        group_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            resolved = self._watch_symbol(conn, symbol)
            try:
                removed = _watchlist_remove_item(conn, resolved, group_id, owner_id)
            except ValueError as exc:
                raise NotFound(str(exc)) from exc
            if not removed:
                raise NotFound(f"当前分组不存在自选股：{resolved}")
            return {
                "symbol": resolved,
                "removed": True,
                **({"group_id": group_id} if group_id is not None else {}),
            }

    def watchlist_import(
        self,
        text: str,
        group_id: int | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            table = _load_symbol_table(conn, self.data_dir / "symbol_alias.csv")
            resolution = _resolve_import(text, table)
            try:
                added = _watchlist_add_many(conn, resolution.symbols, group_id, owner_id)
            except ValueError as exc:
                raise NotFound(str(exc)) from exc
            names = self._stock_names(conn, [*added["added"], *added["existing"]])
            return {
                "added": [{"symbol": s, "name": names.get(s, "")} for s in added["added"]],
                "existing": [{"symbol": s, "name": names.get(s, "")} for s in added["existing"]],
                "unknown": list(resolution.unknown),
                "ambiguous": list(resolution.ambiguous),
            }

    def watchlist_groups(self, owner_id: int | None = None) -> list[dict[str, Any]]:
        with self._connection() as conn:
            return _watchlist_groups(conn, owner_id)

    def watchlist_group_create(
        self,
        name: str,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            try:
                return _watchlist_create_group(conn, name, owner_id)
            except ValueError as exc:
                raise Conflict(str(exc)) from exc

    def watchlist_group_rename(
        self,
        group_id: int,
        name: str,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            try:
                return _watchlist_rename_group(conn, group_id, name, owner_id)
            except ValueError as exc:
                raise Conflict(str(exc)) from exc

    def watchlist_group_delete(
        self,
        group_id: int,
        action: str,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            try:
                return _watchlist_delete_group(conn, group_id, action, owner_id)
            except ValueError as exc:
                raise Conflict(str(exc)) from exc

    def watchlist_membership(
        self,
        symbol: str,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]:
        with self._connection() as conn:
            resolved = self._watch_symbol(conn, symbol)
            return _watchlist_membership(conn, resolved, owner_id)

    def _watch_symbol(self, conn: Connection, token: str) -> str:
        table = _load_symbol_table(conn, self.data_dir / "symbol_alias.csv")
        symbol, candidates = _resolve_symbol(token, table)
        if symbol is None:
            detail = f"标的无法唯一确定：{token}"
            if candidates:
                detail += f"（候选：{', '.join(candidates)}）"
            raise NotFound(detail)
        return symbol

    def _stock_names(self, conn: Connection, symbols: Sequence[str]) -> dict[str, str]:
        if not symbols:
            return {}
        with conn.cursor() as cur:
            cur.execute("SELECT symbol, name FROM stock WHERE symbol = ANY(%s)", (list(symbols),))
            return {str(row[0]): str(row[1] or "") for row in cur.fetchall()}

    # ---- 报告索引（票 63）----

    def reports_index(self, limit: int = 12) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 60))
        with self._connection() as conn:
            reference = _latest_trade_date(conn)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    WITH open_days AS (
                  SELECT cal_date
                  FROM trade_calendar
                  WHERE is_open AND cal_date <= %s
                ),
                recent AS (
                  SELECT cal_date FROM open_days ORDER BY cal_date DESC LIMIT %s
                )
                SELECT r.cal_date,
                       EXISTS(
                         SELECT 1 FROM decision_report d WHERE d.trade_date = r.cal_date
                       ) AS has_decision,
                       NOT EXISTS(
                         SELECT 1 FROM open_days o
                         WHERE o.cal_date > r.cal_date
                           AND date_trunc('week', o.cal_date) = date_trunc('week', r.cal_date)
                       ) AS week_end,
                       NOT EXISTS(
                         SELECT 1 FROM open_days o
                         WHERE o.cal_date > r.cal_date
                           AND date_trunc('month', o.cal_date) = date_trunc('month', r.cal_date)
                       ) AS month_end
                FROM recent r
                ORDER BY r.cal_date DESC
                """,
                    (reference, capped),
                )
                rows = cur.fetchall()
        result = []
        for cal_date, has_decision, week_end, month_end in rows:
            result.append(
                jsonable(
                    {
                        "trade_date": cal_date,
                        "has_decision": bool(has_decision),
                        "has_weekly": bool(week_end and has_decision),
                        "has_monthly": bool(month_end and has_decision),
                    }
                )
            )
        return result

    # ---- LLM 分析（票 64）----

    def llm_analyses(self, trade_date: date) -> list[dict[str, Any]]:
        with self._connection() as conn:
            return _llm_analyses(conn, trade_date)

    def llm_analysis(self, trade_date: date, symbol: str) -> dict[str, Any]:
        with self._connection() as conn:
            row = _llm_analysis(conn, trade_date, symbol)
            if row is None:
                raise NotFound(f"{trade_date} 没有 {symbol} 的 LLM 分析")
            row["checks"] = {
                "claims": _llm_claim_checks(conn, int(row["analysis_id"])),
                "outcomes": _llm_outcome_checks(conn, int(row["analysis_id"])),
            }
            row["feedback"] = _llm_feedback(conn, int(row["analysis_id"]))
            return row

    def llm_analysis_checks(self, analysis_id: int) -> dict[str, Any]:
        with self._connection() as conn:
            row = _llm_analysis_by_id(conn, analysis_id)
            if row is None:
                raise NotFound(f"LLM 分析 {analysis_id} 不存在")
            return {
                "analysis": row,
                "claims": _llm_claim_checks(conn, analysis_id),
                "outcomes": _llm_outcome_checks(conn, analysis_id),
            }

    # ---- TCA ----

    def tca_summary(
        self,
        start: date | None = None,
        end: date | None = None,
        source: str | None = None,
        period: str = "daily",
    ) -> dict[str, Any]:
        with self._connection() as conn:
            records = load_tca_records(conn, start=start, end=end, source=source)
        return aggregate_records(records, period=period, start=start, end=end, source=source)

    # ---- 血缘 / 重放 / 数据修正 ----

    def lineage(self, strategy_id: int, owner_id: int | None = None) -> dict[str, Any]:
        with self._connection() as conn:
            return self._lineage_payload(conn, strategy_id, owner_id=owner_id)

    def replay_lineage(
        self,
        strategy_id: int,
        data_snapshot_date: date | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            payload = self._lineage_payload(
                conn,
                strategy_id,
                snapshot_override=data_snapshot_date,
                owner_id=owner_id,
            )
        assessment = _assess_replay(payload)
        return jsonable({**payload, **assessment})

    def _lineage_payload(
        self,
        conn: Connection,
        strategy_id: int,
        *,
        snapshot_override: date | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        stored = get_strategy(conn, strategy_id)
        if stored is None or (owner_id is not None and stored.owner_id != owner_id):
            raise NotFound(f"策略 {strategy_id} 不存在")

        snapshot = snapshot_override or _date_or_none(stored.lineage.get("data_snapshot_date"))
        factor_versions = {
            str(name): int(version)
            for name, version in (stored.lineage.get("factor_versions") or {}).items()
        }
        names = list(dict.fromkeys([*stored.config.factor_names, *factor_versions]))
        factors = [
            _factor_lineage_entry(
                name,
                factor_versions.get(name),
                get_factor_lineage(conn, name, snapshot) if snapshot else None,
            )
            for name in names
        ]
        history = get_correction_history(conn, None, limit=200)
        corrections = [_correction_row(item) for item in history if item.factor_name in set(names)]
        return jsonable(
            {
                "strategy_id": stored.strategy_id,
                "name": stored.name,
                "version": stored.version,
                "status": stored.status,
                "config_hash": stored.config.config_hash,
                "data_snapshot_date": snapshot,
                "lineage": stored.lineage,
                "factors": factors,
                "corrections": corrections,
            }
        )

    def corrections(
        self,
        factor_name: str | None = None,
        start: date | None = None,
        end: date | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 500))
        with self._connection() as conn:
            history = get_correction_history(conn, factor_name, start, end, limit=capped)
        return [_correction_row(item) for item in history]

    # ---- 模拟组合（P0） ----

    def paper_portfolios(self, owner_id: int | None = None) -> list[dict[str, Any]]:
        join_sql = ""
        where_sql = ""
        params: tuple[Any, ...] = ()
        if owner_id is not None:
            join_sql = "JOIN strategy_config s ON s.strategy_id = p.strategy_id "
            where_sql = "WHERE s.owner_id = %s "
            params = (owner_id,)
        with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""
                SELECT p.*, n.nav AS latest_nav, n.drawdown AS latest_drawdown,
                       COALESCE(pos.n, 0) AS position_count
                FROM paper_portfolio p
                {join_sql}
                LEFT JOIN LATERAL (
                  SELECT nav, drawdown FROM paper_portfolio_nav
                  WHERE portfolio_id = p.portfolio_id
                  ORDER BY trade_date DESC LIMIT 1
                ) n ON true
                LEFT JOIN LATERAL (
                  SELECT count(*) AS n FROM paper_portfolio_position q
                  WHERE q.portfolio_id = p.portfolio_id
                    AND q.trade_date = (
                      SELECT max(trade_date) FROM paper_portfolio_position
                      WHERE portfolio_id = p.portfolio_id
                    )
                ) pos ON true
                {where_sql}
                ORDER BY (p.status = 'active') DESC, p.name
                """,
                params,
            )
            rows = cur.fetchall()
            badges = _strategy_badges(conn, [int(row["strategy_id"]) for row in rows])
        return [
            {**_paper_summary(dict(row)), **badges.get(int(row["strategy_id"]), {})} for row in rows
        ]

    def paper_portfolio_detail(
        self,
        portfolio_id: int,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT p.*, n.nav AS latest_nav, n.drawdown AS latest_drawdown,
                       COALESCE(pos.n, 0) AS position_count
                FROM paper_portfolio p
                LEFT JOIN LATERAL (
                  SELECT nav, drawdown FROM paper_portfolio_nav
                  WHERE portfolio_id = p.portfolio_id
                  ORDER BY trade_date DESC LIMIT 1
                ) n ON true
                LEFT JOIN LATERAL (
                  SELECT count(*) AS n FROM paper_portfolio_position q
                  WHERE q.portfolio_id = p.portfolio_id
                    AND q.trade_date = (
                      SELECT max(trade_date) FROM paper_portfolio_position
                      WHERE portfolio_id = p.portfolio_id
                    )
                ) pos ON true
                WHERE p.portfolio_id = %s
                """,
                (portfolio_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise NotFound(f"模拟组合 {portfolio_id} 不存在")
            if owner_id is not None:
                cur.execute(
                    "SELECT 1 FROM strategy_config WHERE strategy_id = %s AND owner_id = %s",
                    (int(row["strategy_id"]), owner_id),
                )
                if cur.fetchone() is None:
                    raise NotFound(f"模拟组合 {portfolio_id} 不存在")
            cur.execute(
                """
                SELECT trade_date, nav, benchmark_nav, drawdown
                FROM paper_portfolio_nav WHERE portfolio_id = %s
                ORDER BY trade_date
                """,
                (portfolio_id,),
            )
            nav = [
                {
                    "trade_date": item["trade_date"],
                    "nav": float(item["nav"]),
                    "benchmark_nav": _float_or_none(item["benchmark_nav"]),
                    "drawdown": float(item["drawdown"] or 0.0),
                }
                for item in cur.fetchall()
            ]
            cur.execute(
                """
                SELECT symbol, name, industry, quantity, avg_cost, last_price,
                       market_value, weight
                FROM paper_portfolio_position
                WHERE portfolio_id = %s AND trade_date = (
                  SELECT max(trade_date) FROM paper_portfolio_position
                  WHERE portfolio_id = %s
                )
                ORDER BY market_value DESC NULLS LAST, symbol
                """,
                (portfolio_id, portfolio_id),
            )
            positions = [
                {
                    "symbol": item["symbol"],
                    "name": item["name"],
                    "industry": item["industry"],
                    "quantity": int(item["quantity"]),
                    "avg_cost": _float_or_none(item["avg_cost"]),
                    "last_price": _float_or_none(item["last_price"]),
                    "market_value": _float_or_none(item["market_value"]),
                    "weight": _float_or_none(item["weight"]),
                }
                for item in cur.fetchall()
            ]
            cur.execute(
                """
                SELECT signal_date, trade_date, symbol, side, quantity, price, fee, amount,
                       reason, cost, pnl, holding_days, signal_reason
                FROM paper_portfolio_trade WHERE portfolio_id = %s
                ORDER BY trade_date DESC, id ASC LIMIT 100
                """,
                (portfolio_id,),
            )
            trades = [_paper_trade(dict(item)) for item in cur.fetchall()]
            cur.execute(
                """
                SELECT max(trade_date) AS latest_trade_date
                FROM paper_portfolio_trade WHERE portfolio_id = %s
                """,
                (portfolio_id,),
            )
            latest_trade_date = require_row(cur.fetchone())["latest_trade_date"]
            cur.execute(
                """
                SELECT t.symbol,
                       COALESCE(max(pos.name), max(s.name)) AS name,
                       min(t.trade_date) AS first_trade_date,
                       max(t.trade_date) AS last_trade_date,
                       count(*) AS trades,
                       count(*) FILTER (WHERE t.side = 'buy') AS buys,
                       count(*) FILTER (WHERE t.side = 'sell') AS sells,
                       COALESCE(sum(t.amount) FILTER (WHERE t.side = 'buy'), 0) AS buy_amount,
                       COALESCE(sum(t.pnl), 0) AS realized_pnl,
                       COALESCE(sum(t.fee), 0) AS fee_total,
                       avg(t.holding_days) FILTER (
                         WHERE t.side = 'sell' AND t.holding_days IS NOT NULL
                       ) AS avg_holding_days
                FROM paper_portfolio_trade t
                LEFT JOIN stock s ON s.symbol = t.symbol
                LEFT JOIN LATERAL (
                  SELECT name FROM paper_portfolio_position q
                  WHERE q.portfolio_id = t.portfolio_id
                    AND q.symbol = t.symbol
                    AND q.trade_date = (
                      SELECT max(trade_date) FROM paper_portfolio_position
                      WHERE portfolio_id = t.portfolio_id
                    )
                ) pos ON true
                WHERE t.portfolio_id = %s
                GROUP BY t.symbol
                """,
                (portfolio_id,),
            )
            stats = {item["symbol"]: dict(item) for item in cur.fetchall()}
            badge = _strategy_badges(conn, [int(row["strategy_id"])])
        position_map = {item["symbol"]: item for item in positions}
        symbols: list[dict[str, Any]] = []
        for symbol, stat in stats.items():
            position = position_map.get(symbol, {})
            held = int(position.get("quantity", 0)) > 0
            realized = float(stat["realized_pnl"] or 0.0)
            open_pnl = None
            if held:
                cost = position["avg_cost"]
                last_price = position["last_price"]
                if cost is not None and last_price is not None:
                    open_pnl = (last_price - cost) * int(position["quantity"])
            buy_amount = float(stat["buy_amount"] or 0.0)
            total_pnl = realized + (open_pnl or 0.0)
            symbols.append(
                {
                    "symbol": symbol,
                    "name": position["name"] if held and position.get("name") else stat["name"],
                    "status": "holding" if held else "closed",
                    "first_trade_date": stat["first_trade_date"],
                    "last_trade_date": stat["last_trade_date"],
                    "trades": int(stat["trades"]),
                    "buys": int(stat["buys"]),
                    "sells": int(stat["sells"]),
                    "realized_pnl": realized,
                    "open_pnl": open_pnl,
                    "total_pnl": total_pnl,
                    "return_pct": total_pnl / buy_amount if buy_amount > 0 else None,
                    "fee_total": float(stat["fee_total"] or 0.0),
                    "avg_holding_days": _float_or_none(stat["avg_holding_days"]),
                    "quantity": int(position["quantity"]) if held else 0,
                    "avg_cost": position["avg_cost"] if held else None,
                    "last_price": position["last_price"] if held else None,
                    "market_value": position["market_value"] if held else None,
                    "weight": position["weight"] if held else None,
                }
            )
        symbols.sort(
            key=lambda item: (
                0 if item["status"] == "holding" else 1,
                -(item["total_pnl"] or 0.0),
            )
        )
        return {
            **_paper_summary(dict(row)),
            **badge.get(int(row["strategy_id"]), {}),
            "nav": nav,
            "positions": positions,
            "trades": trades,
            "latest_trade_date": latest_trade_date,
            "symbols": symbols,
        }

    def paper_portfolio_symbol_trades(
        self,
        portfolio_id: int,
        symbol: str,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]:
        with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT p.strategy_id FROM paper_portfolio p
                WHERE p.portfolio_id = %s
                """,
                (portfolio_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise NotFound(f"模拟组合 {portfolio_id} 不存在")
            if owner_id is not None:
                cur.execute(
                    "SELECT 1 FROM strategy_config WHERE strategy_id = %s AND owner_id = %s",
                    (int(row["strategy_id"]), owner_id),
                )
                if cur.fetchone() is None:
                    raise NotFound(f"模拟组合 {portfolio_id} 不存在")
            cur.execute(
                """
                SELECT signal_date, trade_date, symbol, side, quantity, price, fee, amount,
                       reason, cost, pnl, holding_days, signal_reason
                FROM paper_portfolio_trade
                WHERE portfolio_id = %s AND symbol = %s
                ORDER BY trade_date, id
                """,
                (portfolio_id, symbol),
            )
            return [_paper_trade(dict(item)) for item in cur.fetchall()]

    def paper_portfolio_trades(
        self,
        portfolio_id: int,
        start_date: date | None = None,
        end_date: date | None = None,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]:
        with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT strategy_id FROM paper_portfolio WHERE portfolio_id = %s",
                (portfolio_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise NotFound(f"模拟组合 {portfolio_id} 不存在")
            if owner_id is not None:
                cur.execute(
                    "SELECT 1 FROM strategy_config WHERE strategy_id = %s AND owner_id = %s",
                    (int(row["strategy_id"]), owner_id),
                )
                if cur.fetchone() is None:
                    raise NotFound(f"模拟组合 {portfolio_id} 不存在")
            conditions: list[LiteralString] = ["portfolio_id = %s"]
            params: list[Any] = [portfolio_id]
            if start_date is not None:
                conditions.append("trade_date >= %s")
                params.append(start_date)
            if end_date is not None:
                conditions.append("trade_date <= %s")
                params.append(end_date)
            cur.execute(
                f"""
                SELECT signal_date, trade_date, symbol, side, quantity, price, fee, amount,
                       reason, cost, pnl, holding_days, signal_reason
                FROM paper_portfolio_trade
                WHERE {" AND ".join(conditions)}
                ORDER BY trade_date DESC, id ASC
                """,
                params,
            )
            return [_paper_trade(dict(item)) for item in cur.fetchall()]

    def rebuild_paper_portfolios(self, trade_date: date | None = None) -> dict[str, Any]:
        from quant.portfolio.paper import rebuild_paper_portfolios as rebuild

        with self._connection() as conn:
            rows = rebuild(conn, self.data_dir, trade_date=trade_date)
            conn.commit()
        failures = [row for row in rows if row.get("error")]
        end_dates = [row["end_date"] for row in rows if row.get("end_date")]
        nav_days = sum(int(row.get("nav_days") or 0) for row in rows)
        return {
            "trade_date": max(end_dates) if end_dates else trade_date,
            "portfolios": len(rows),
            "nav_days": nav_days,
            "failures": failures,
            "items": rows,
        }

    # ---- 策略健康与提醒（P0-2；P1-4 扩展规则与订阅） ----

    def strategy_health(self, owner_id: int | None = None) -> list[dict[str, Any]]:
        owner_sql = "WHERE s.owner_id = %s " if owner_id is not None else ""
        with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""
                SELECT h.*, s.name AS strategy_name
                FROM strategy_health h
                JOIN strategy_config s ON s.strategy_id = h.strategy_id
                {owner_sql}
                ORDER BY (h.status = 'alert') DESC, (h.status = 'watch') DESC, h.score
                """,
                (owner_id,) if owner_id is not None else (),
            )
            rows = cur.fetchall()
        return [_health_row(dict(row)) for row in rows]

    def evaluate_strategy_health(self) -> dict[str, Any]:
        from quant.notify.router import build_router
        from quant.strategy.health import evaluate_strategy_health as evaluate

        with self._connection() as conn:
            router = build_router(get_settings(), conn=conn)
            summary = evaluate(conn, router=router)
            conn.commit()
        return summary

    def walk_forward_runs(
        self,
        *,
        strategy_id: int | None = None,
        limit: int = 50,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]:
        from quant.backtest.walk_forward import list_runs

        with self._connection() as conn:
            return list_runs(conn, strategy_id=strategy_id, limit=limit, owner_id=owner_id)

    def walk_forward_run(self, wf_id: int, owner_id: int | None = None) -> dict[str, Any]:
        from quant.backtest.walk_forward import get_run

        with self._connection() as conn:
            run = get_run(conn, wf_id)
            if run is not None and owner_id is not None:
                cur = conn.cursor()
                cur.execute(
                    "SELECT 1 FROM strategy_config WHERE strategy_id = %s AND owner_id = %s",
                    (int(run["strategy_id"]), owner_id),
                )
                if cur.fetchone() is None:
                    run = None
                cur.close()
        if run is None:
            raise NotFound(f"复验记录 {wf_id} 不存在")
        return run

    def alerts(
        self,
        *,
        kind: str | None = None,
        severity: str | None = None,
        unread: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        clauses: list[LiteralString] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = %s")
            params.append(kind)
        if severity:
            clauses.append("severity = %s")
            params.append(severity)
        if unread:
            clauses.append("read_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT * FROM alert_event {where} ORDER BY created_at DESC LIMIT %s",  # noqa: S608 - 条件均为白名单拼接
                (*params, int(limit)),
            )
            rows = cur.fetchall()
            cur.execute("SELECT count(*) AS n FROM alert_event WHERE read_at IS NULL")
            unread_count = int(require_row(cur.fetchone())["n"] or 0)
        return {"items": [_alert_row(dict(row)) for row in rows], "unread": unread_count}

    def mark_alert_read(self, alert_id: int) -> dict[str, Any]:
        with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "UPDATE alert_event SET read_at = COALESCE(read_at, now()) "
                "WHERE alert_id = %s RETURNING *",
                (alert_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise NotFound(f"提醒 {alert_id} 不存在")
        return _alert_row(dict(row))

    def mark_all_alerts_read(self) -> dict[str, Any]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("UPDATE alert_event SET read_at = now() WHERE read_at IS NULL")
            updated = cur.rowcount
        return {"updated": int(updated or 0)}

    def daily_brief(self, today: date | None = None) -> dict[str, Any]:
        with self._connection() as conn:
            return build_daily_brief(conn, str(self.data_dir), today=today)

    def data_quality(self, today: date | None = None) -> dict[str, Any]:
        from quant.data.quality import collect_quality_report

        with self._connection() as conn:
            return collect_quality_report(conn, self.data_dir, today=today)

    def alert_rules(self) -> list[dict[str, Any]]:
        from quant.alerts.rules import load_rules

        with self._connection() as conn:
            return jsonable(load_rules(conn))

    def set_alert_rule(self, rule_key: str, enabled: bool) -> dict[str, Any]:
        from quant.alerts.rules import set_rule_enabled

        with self._connection() as conn:
            row = set_rule_enabled(conn, rule_key, enabled)
        if row is None:
            raise NotFound(f"告警规则 {rule_key} 不存在")
        return jsonable(row)

    def run_alert_rules(
        self, today: date | None = None, router: NotifyRouter | None = None
    ) -> dict[str, Any]:
        from quant.alerts.rules import evaluate_rules
        from quant.notify.router import build_router

        with self._connection() as conn:
            active = router or build_router(get_settings(), conn=conn)
            summary = evaluate_rules(conn, router=active, today=today)
            conn.commit()
        return summary

    def alert_subscriptions(self) -> dict[str, list[str]]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT kind, channel, enabled FROM alert_subscription ORDER BY kind, channel"
            )
            rows = cur.fetchall()
        result: dict[str, list[str]] = {}
        for kind, channel, enabled in rows:
            slot = result.setdefault(str(kind), [])
            if enabled:
                slot.append(str(channel))
        return result

    def set_alert_subscription(
        self, kind: str, channels: list[str], available: list[str]
    ) -> dict[str, list[str]]:
        selected = set(channels)
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM alert_subscription WHERE kind = %s", (kind,))
            if available:
                cur.executemany(
                    "INSERT INTO alert_subscription (kind, channel, enabled) VALUES (%s, %s, %s)",
                    [(kind, channel, channel in selected) for channel in available],
                )
        return self.alert_subscriptions()


# ---- 序列化工具 ----


def _health_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "strategy_id": int(row["strategy_id"]),
        "strategy_name": str(row.get("strategy_name") or ""),
        "portfolio_id": int(row["portfolio_id"]) if row.get("portfolio_id") is not None else None,
        "status": str(row["status"]),
        "score": _float_or_none(row.get("score")),
        "as_of": row["as_of"],
        "metrics": _mapping(row.get("metrics")),
        "reasons": list(row.get("reasons") or []),
        "updated_at": row["updated_at"],
    }


def _alert_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "alert_id": int(row["alert_id"]),
        "created_at": row["created_at"],
        "kind": str(row["kind"]),
        "severity": str(row["severity"]),
        "source": str(row["source"]),
        "source_ref": row.get("source_ref"),
        "trade_date": row.get("trade_date"),
        "title": str(row["title"]),
        "body": row.get("body"),
        "payload": _mapping(row.get("payload")),
        "read_at": row.get("read_at"),
        "delivered": _mapping(row.get("delivered")),
    }


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _paper_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "portfolio_id": int(row["portfolio_id"]),
        "strategy_id": int(row["strategy_id"]),
        "name": str(row["name"]),
        "status": str(row["status"]),
        "initial_cash": float(row["initial_cash"]),
        "window_days": int(row["window_days"]),
        "start_date": row["start_date"],
        "end_date": row["end_date"],
        "nav_updated_at": row["nav_updated_at"],
        "metrics": _mapping(row.get("metrics")),
        "latest_nav": _float_or_none(row.get("latest_nav")),
        "latest_drawdown": _float_or_none(row.get("latest_drawdown")),
        "position_count": int(row.get("position_count") or 0),
    }


def _paper_trade(row: dict[str, Any]) -> dict[str, Any]:
    holding_days = row.get("holding_days")
    return {
        "signal_date": row["signal_date"],
        "trade_date": row["trade_date"],
        "symbol": row["symbol"],
        "side": row["side"],
        "quantity": int(row["quantity"]),
        "price": float(row["price"]),
        "fee": float(row["fee"] or 0.0),
        "amount": float(row["amount"] or 0.0),
        "reason": row.get("reason"),
        "signal_reason": row.get("signal_reason"),
        "cost": _float_or_none(row.get("cost")),
        "pnl": _float_or_none(row.get("pnl")),
        "holding_days": int(holding_days) if holding_days is not None else None,
    }


def _normalize_backtest_scope(payload: dict[str, Any]) -> list[str] | None:
    """剥离并规范化回测股票范围；None 表示兼容旧请求的全市场回测。"""
    has_symbols = "symbols" in payload
    raw_symbols = payload.pop("symbols", None)
    raw_all_market = payload.pop("all_market", False)
    payload.pop("confirm", None)
    if raw_all_market is None:
        raw_all_market = False
    if not isinstance(raw_all_market, bool):
        raise ValueError("all_market 必须是布尔值")

    if raw_symbols is None:
        symbols: list[str] = []
    elif isinstance(raw_symbols, str):
        symbols = [item.strip().upper() for item in raw_symbols.split(",") if item.strip()]
    elif isinstance(raw_symbols, Sequence) and not isinstance(raw_symbols, (bytes, bytearray)):
        symbols = [str(item).strip().upper() for item in raw_symbols if str(item).strip()]
    else:
        raise ValueError("symbols 必须是股票代码数组或逗号分隔字符串")
    symbols = list(dict.fromkeys(symbols))
    invalid = [symbol for symbol in symbols if not re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", symbol)]
    if invalid:
        raise ValueError(f"股票代码格式错误：{', '.join(invalid)}；示例 000001.SZ")
    if raw_all_market and symbols:
        raise ValueError("all_market 与 symbols 不能同时指定")
    if raw_all_market:
        return None
    if has_symbols and not symbols:
        raise ValueError("symbols 不能为空；请指定股票，或使用 all_market=true")
    return symbols or None


def _normalize_universe_index(payload: dict[str, Any]) -> str | None:
    """剥离并校验指数池代码；None 表示不使用指数池。"""
    raw = payload.pop("universe_index", None)
    if raw is None or raw == "":
        return None
    text = str(raw).strip().upper()
    if not re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", text):
        raise ValueError(f"指数代码格式错误：{text}；示例 000300.SH")
    return text


def _apply_universe_params(
    params: dict[str, Any], universe: Mapping[str, Any] | None
) -> dict[str, Any]:
    """把后端解析出的股票池来源写进回测参数快照。"""
    if not universe:
        return params
    params["universe_source"] = universe.get("source")
    params["universe_label"] = universe.get("label")
    params["index_code"] = universe.get("index_code")
    params["member_snap_date"] = universe.get("member_snap_date")
    params["universe_size"] = universe.get("size")
    params["industry_version"] = universe.get("industry_version")
    params["all_market"] = universe.get("source") == "all"
    return params


def _run_params(
    settings: StrategyRunSettings,
    rebalance: str,
    *,
    symbols: Sequence[str] | None = None,
    universe_index: str | None = None,
    rule_set_hash: str | None = None,
) -> dict[str, Any]:
    params = {
        "start": settings.start.isoformat(),
        "end": settings.end.isoformat(),
        "rebalance": rebalance,
        "initial_cash": settings.initial_cash,
        "fee": settings.fee,
        "stamp": settings.stamp,
        "slippage": settings.slippage,
        "participation_cap": settings.participation_cap,
        "deal": settings.deal,
        "adjust": "hfq",
        "dividend_tax_rate": settings.dividend_tax_rate,
        "symbols": list(symbols or []),
        "universe_index": universe_index,
        "universe_source": (
            "explicit" if symbols is not None else ("index" if universe_index else "all")
        ),
        "all_market": symbols is None and universe_index is None,
    }
    if rule_set_hash is not None:
        params["rule_set_hash"] = rule_set_hash
    if settings.rule_book is not None:
        params["cost_model"] = cost_snapshot.freeze(settings, settings.rule_book)
    return params


def _factor_lineage_entry(
    factor_name: str,
    expected_version: int | None,
    lineage: FactorLineage | None,
) -> dict[str, Any]:
    return jsonable(
        {
            "factor_name": factor_name,
            "expected_version": expected_version,
            "factor_version": lineage.factor_version if lineage else None,
            "lineage_found": lineage is not None,
            "data_snapshot_date": lineage.data_snapshot_date if lineage else None,
            "input_hash": lineage.input_hash if lineage else "",
            "output_hash": lineage.output_hash if lineage else "",
            "created_at": lineage.created_at if lineage else None,
        }
    )


def _correction_row(item: Any) -> dict[str, Any]:
    return jsonable(
        {
            "correction_id": item.correction_id,
            "factor_name": item.factor_name,
            "correction_date": item.correction_date,
            "affected_start_date": item.affected_date_range[0],
            "affected_end_date": item.affected_date_range[1],
            "correction_type": item.correction_type,
            "old_version": item.old_version,
            "new_version": item.new_version,
            "reason": item.reason,
            "created_at": item.created_at,
        }
    )


def _assess_replay(payload: Mapping[str, Any]) -> dict[str, Any]:
    """按血缘校验因子版本与哈希；未持久化输入快照，不做重算。"""
    factors = list(payload.get("factors") or [])
    notes: list[str] = []
    consistent: bool | None = True
    if not factors:
        consistent = None
        notes.append("策略未引用因子，无血缘可校验")
    for row in factors:
        name = row.get("factor_name")
        if not row.get("lineage_found"):
            consistent = False
            notes.append(f"{name} 在 {payload.get('data_snapshot_date')} 无因子血缘")
            continue
        expected = row.get("expected_version")
        if expected is not None and row.get("factor_version") != expected:
            consistent = False
            notes.append(
                f"{name} 版本不一致：血缘 v{row.get('factor_version')}，策略记录 v{expected}"
            )
        if not row.get("input_hash") or not row.get("output_hash"):
            consistent = False
            notes.append(f"{name} 血缘缺少输入或输出哈希")
    notes.append("按血缘校验版本与哈希；输入快照未持久化，不执行重算")
    return {"consistent": consistent, "notes": notes}


def _strategy_summary(
    stored: StoredStrategy, ai_factor_names: frozenset[str] | set[str] = frozenset()
) -> dict[str, Any]:
    origin = strategy_origin_payload(
        config=stored.config,
        origin=stored.origin,
        last_editor=stored.last_editor,
        ai_campaign_id=stored.ai_campaign_id,
        ai_trial_id=stored.ai_trial_id,
        ai_factor_names=ai_factor_names,
    )
    return {
        "strategy_id": stored.strategy_id,
        "name": stored.name,
        "version": stored.version,
        "status": stored.status,
        "config_hash": stored.config.config_hash,
        "created_at": jsonable(stored.created_at),
        **origin,
    }


def _saved_strategy(saved: SavedStrategy) -> dict[str, Any]:
    return {
        "strategy_id": saved.strategy_id,
        "name": saved.name,
        "version": saved.version,
        "config_hash": saved.config_hash,
        "created": saved.created,
    }


def _strategy_detail(
    stored: StoredStrategy, ai_factor_names: frozenset[str] | set[str] = frozenset()
) -> dict[str, Any]:
    detail = _strategy_summary(stored, ai_factor_names)
    detail["config"] = stored.config.to_dict()
    detail["lineage"] = stored.lineage
    return jsonable(detail)


def _ai_factor_names(conn: Connection) -> set[str]:
    """已注册的 AI 因子名（`factor_registry.source_type='ai'`）；无表时按空集处理。"""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('factor_registry')")
        row = cur.fetchone()
        if not row or row[0] is None:
            return set()
        cur.execute("SELECT name FROM factor_registry WHERE source_type = 'ai'")
        return {str(item[0]) for item in cur.fetchall()}


def _strategy_badges(conn: Connection, strategy_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """按策略 id 批量取来源徽标载荷（列表页整批一次查询）。"""
    ids = sorted({int(item) for item in strategy_ids})
    if not ids:
        return {}
    ai_names = _ai_factor_names(conn)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_id, origin, last_editor, config, ai_campaign_id, ai_trial_id "
            "FROM strategy_config WHERE strategy_id = ANY(%s)",
            (ids,),
        )
        rows = cur.fetchall()
    return {
        int(row[0]): strategy_origin_payload(
            config=row[3] or {},
            origin=row[1],
            last_editor=row[2],
            ai_campaign_id=row[4],
            ai_trial_id=row[5],
            ai_factor_names=ai_names,
        )
        for row in rows
    }


def _factor_row(row: Sequence[Any]) -> dict[str, Any]:
    metadata = jsonable(row[11]) if row[11] else {}
    metadata = metadata if isinstance(metadata, dict) else {}
    source_type = str(row[8])
    return {
        "factor_id": int(row[0]),
        "name": str(row[1]),
        "display_name": str(row[9]),
        "description": str(row[10]),
        "category": str(row[2]),
        "func_name": str(row[3]),
        "version": int(row[6]),
        "status": str(row[7]),
        "source_type": source_type,
        "params": jsonable(row[4]) if row[4] else {},
        "preprocess": jsonable(row[5]) if row[5] else [],
        "metadata": metadata,
        "rule_version": str(metadata.get("rule_version") or f"v{int(row[6])}"),
        "data_missing_flags": list(metadata.get("data_missing_flags") or []),
        **factor_origin_payload(source_type),
    }


def _factor_summary(
    factor_id: int, spec: FactorSpec, *, source_type: str = "system"
) -> dict[str, Any]:
    return {
        "factor_id": factor_id,
        "name": spec.name,
        "display_name": spec.display_name,
        "description": spec.description,
        "category": spec.category,
        "func_name": spec.func_name,
        "version": spec.version,
        "status": spec.status,
        "source_type": source_type,
        "params": spec.params,
        "preprocess": spec.preprocess,
        "metadata": spec.metadata,
        "rule_version": str(spec.metadata.get("rule_version") or f"v{spec.version}"),
        "data_missing_flags": list(spec.metadata.get("data_missing_flags") or []),
        **factor_origin_payload(source_type),
    }


def _factor_name(value: object) -> str:
    name = str(value).strip()
    if not name:
        raise ValueError("因子名称不能为空")
    return name


def _validate_factor_func(func_name: str) -> None:
    prefix = "quant.factor.factors."
    if not func_name.startswith(prefix):
        raise ValueError("计算函数必须位于 quant.factor.factors 包内")
    module_path, _, function_name = func_name.rpartition(".")
    try:
        module = importlib.import_module(module_path)
        function = getattr(module, function_name)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"计算函数不可导入：{func_name}") from exc
    if not callable(function):
        raise ValueError(f"计算函数不可调用：{func_name}")


def _error_summary(exc: BaseException, limit: int = 500) -> str:
    text = str(exc).strip()
    first_line = text.splitlines()[0].strip() if text else ""
    summary = f"{type(exc).__name__}: {first_line}" if first_line else type(exc).__name__
    return summary[:limit]


def _backtest_row(row: Sequence[Any]) -> dict[str, Any]:
    metrics = row[5]
    if isinstance(metrics, str):
        metrics = json.loads(metrics)
    created_at = row[6]
    data = {
        "run_id": int(row[0]),
        "strategy_id": int(row[1]),
        "strategy_name": row[7],
        "status": str(row[3]),
        "params": _mapping(row[2]),
        "metrics": _mapping(metrics) if metrics else None,
        "result_path": row[4],
        "created_at": (
            created_at.isoformat() if isinstance(created_at, (datetime, date)) else created_at
        ),
    }
    if isinstance(data["params"].get("cost_model"), dict):
        data["params"]["cost_model"] = {
            key: value for key, value in data["params"]["cost_model"].items() if key != "rules"
        }
    error = row[8] if len(row) > 8 else None
    if isinstance(metrics, Mapping) and metrics.get("error"):
        error = error or metrics["error"]
    if error:
        data["error"] = str(error)
    return jsonable(data)


def _has_table(conn: Connection, name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{name}",))
        row = cur.fetchone()
    return bool(row and row[0])


def _latest_trade_date(conn: Connection) -> date:
    return _calendar_latest_trade_date(conn)


def _latest_data_trade_date(conn: Connection) -> date:
    """最近一个有市场数据的交易日：全市场资金流优先，再回退到其它日更表与交易日历。

    交易日历的「最近开市日」可能是今天，但当日数据要等日终采集后才存在，
    数据页默认按这个口径取数，避免开盘前打开就落在空数据日。
    """
    for table in ("fund_flow", "limit_pool", "daily_valuation"):
        if not _has_table(conn, table):
            continue
        with conn.cursor() as cur:
            cur.execute(f"SELECT max(trade_date) FROM {table}")
            row = cur.fetchone()
        if row and row[0] is not None:
            return row[0]
    return _latest_trade_date(conn)


def _pipeline_run_row(row: Sequence[Any], *, with_steps: bool) -> dict[str, Any]:
    steps = _step_list(row[5])
    payload: dict[str, Any] = {
        "run_id": int(row[0]),
        "trade_date": row[1],
        "data_snapshot_date": row[2],
        "mode": str(row[3]),
        "status": str(row[4]),
        "started_at": row[7],
        "finished_at": row[8],
        "error": row[6],
    }
    if with_steps:
        payload["steps"] = steps
    payload["steps_summary"] = {
        str(step["name"]): str(step.get("status")) for step in steps if step.get("name")
    }
    return jsonable(payload)


def _step_list(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        parsed = json.loads(value)
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _records(frame: Any) -> list[dict[str, Any]]:
    if frame is None:
        return []
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return []
    reset = frame.reset_index()
    records = cast(list[dict[str, Any]], reset.to_dict(orient="records"))
    return cast(list[dict[str, Any]], jsonable(records))


def _date_or_none(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    parsed = json.loads(path.read_text(encoding="utf-8"))
    return parsed if isinstance(parsed, dict) else {}
