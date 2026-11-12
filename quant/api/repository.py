"""API 仓储层：PgRepository 封装现有 store/diagnostics/回测模块。

路由只依赖 Repository 协议，测试用 FakeRepository 注入，避免依赖真实 PG。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol, cast

import pandas as pd
from psycopg.connection import Connection

from quant.backtest.hit_tracking import hit_rate_summary, hit_rate_timeseries
from quant.backtest.strategy_runner import (
    StrategyRunSettings,
    run_strategy_backtest,
)
from quant.core.config import get_settings
from quant.core.db import connect
from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.data.news.store import load_news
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
from quant.lineage import FactorLineage, get_factor_lineage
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
    sentiment_review as _sentiment_review,
)
from quant.market_review import (
    top_traders_review as _top_traders_review,
)
from quant.market_review import (
    volume_review as _volume_review,
)
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.freshness import filters_unavailable, pipeline_steps
from quant.pipeline.reasons import market_summary
from quant.reporting.decision import decision_history, load_decision
from quant.reporting.report import build_report
from quant.strategy.config import SavedStrategy, StrategyConfig
from quant.strategy.confirm import confirm_payload
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.feasibility import FeasibilityGate, require_feasible
from quant.strategy.store import (
    StoredStrategy,
    clone_strategy,
    get_signal_hits,
    get_signals,
    get_strategy,
    list_strategies,
    save_strategy_config,
    set_strategy_status,
)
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
    remove_item as _watchlist_remove_item,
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

    def list_strategies(self, status: str | None = None) -> list[dict[str, Any]]: ...

    def get_strategy(self, strategy_id: int) -> dict[str, Any]: ...

    def create_strategy(self, data: Mapping[str, Any], status: str = "draft") -> dict[str, Any]: ...

    def save_strategy(
        self,
        strategy_id: int,
        data: Mapping[str, Any],
        status: str | None = None,
    ) -> dict[str, Any]: ...

    def clone_strategy(
        self,
        strategy_id: int,
        new_name: str,
        status: str = "draft",
    ) -> dict[str, Any]: ...

    def signals(
        self,
        strategy_id: int,
        trade_date: date | None = None,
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

    def factors(self, category: str | None = None) -> list[dict[str, Any]]: ...

    def factor_registry(self, category: str | None = None) -> dict[str, Any]: ...

    def factor_ic(self, identifier: str) -> dict[str, Any]: ...

    def factor_lifecycle(
        self,
        factor_name: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]: ...

    def list_backtest_runs(
        self,
        strategy_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]: ...

    def submit_backtest(
        self,
        strategy_id: int,
        overrides: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def backtest_report(self, run_id: int) -> dict[str, Any]: ...

    def replay(self, trade_date: date) -> dict[str, Any]: ...

    def limit_up_review(self, trade_date: date) -> dict[str, Any]: ...

    def top_traders_review(self, trade_date: date) -> dict[str, Any]: ...

    def volume_review(self, trade_date: date) -> dict[str, Any]: ...

    def sentiment_review(self, trade_date: date) -> dict[str, Any]: ...

    def market_overview(self, trade_date: date) -> dict[str, Any]: ...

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

    def search_symbols(
        self,
        query: str,
        *,
        limit: int = 20,
        board: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def watchlist(self, trade_date: date | None = None) -> dict[str, Any]: ...

    def watchlist_add(self, symbol: str, note: str | None = None) -> dict[str, Any]: ...

    def watchlist_remove(self, symbol: str) -> dict[str, Any]: ...

    def watchlist_import(self, text: str) -> dict[str, Any]: ...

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

    def lineage(self, strategy_id: int) -> dict[str, Any]: ...

    def replay_lineage(
        self,
        strategy_id: int,
        data_snapshot_date: date | None = None,
    ) -> dict[str, Any]: ...

    def corrections(
        self,
        factor_name: str | None = None,
        start: date | None = None,
        end: date | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...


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
        """把上次进程遗留的 running 回测标记为失败（服务重启后调用）。"""
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE backtest_run SET status = 'failed', metrics = %s "
                "WHERE status = 'running' RETURNING run_id",
                (json.dumps({"error": "RuntimeError: 服务重启，回测中断"}),),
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

    def list_strategies(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._connection() as conn:
            stored = list_strategies(conn, status=status)
        return [_strategy_summary(item) for item in stored]

    def get_strategy(self, strategy_id: int) -> dict[str, Any]:
        with self._connection() as conn:
            stored = get_strategy(conn, strategy_id)
        if stored is None:
            raise NotFound(f"策略 {strategy_id} 不存在")
        return _strategy_detail(stored)

    def create_strategy(
        self,
        data: Mapping[str, Any],
        status: str = "draft",
    ) -> dict[str, Any]:
        config = StrategyConfig.from_dict(data)
        with self._connection() as conn:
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
            )
        return _saved_strategy(saved)

    def save_strategy(
        self,
        strategy_id: int,
        data: Mapping[str, Any],
        status: str | None = None,
    ) -> dict[str, Any]:
        config = StrategyConfig.from_dict(data)
        with self._connection() as conn:
            existing = get_strategy(conn, strategy_id)
            if existing is None:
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
            )
            if target_status != existing.status:
                set_strategy_status(conn, saved.strategy_id, target_status)
            updated = get_strategy(conn, saved.strategy_id)
        if updated is None:
            raise NotFound(f"策略 {strategy_id} 保存后读取失败")
        return _strategy_detail(updated)

    def clone_strategy(
        self,
        strategy_id: int,
        new_name: str,
        status: str = "draft",
    ) -> dict[str, Any]:
        with self._connection() as conn:
            if get_strategy(conn, strategy_id) is None:
                raise NotFound(f"策略 {strategy_id} 不存在")
            saved = clone_strategy(conn, strategy_id, new_name, status=status)
        return _saved_strategy(saved)

    # ---- 榜单 ----

    def signals(
        self,
        strategy_id: int,
        trade_date: date | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            stored = get_strategy(conn, strategy_id)
            if stored is None:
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
        items: list[dict[str, Any]] = []
        for signal in signals:
            items.append(
                {
                    "rank": signal.rank,
                    "symbol": signal.symbol,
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

    def factors(self, category: str | None = None) -> list[dict[str, Any]]:
        with self._connection() as conn, conn.cursor() as cur:
            if category:
                cur.execute(
                    "SELECT factor_id, name, category, func_name, params, preprocess, "
                    "version, status FROM factor_registry WHERE category = %s ORDER BY name",
                    (category,),
                )
            else:
                cur.execute(
                    "SELECT factor_id, name, category, func_name, params, preprocess, "
                    "version, status FROM factor_registry ORDER BY name"
                )
            rows = cur.fetchall()
        return [_factor_row(row) for row in rows]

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
                    "SELECT factor_id FROM factor_registry WHERE name = %s",
                    (spec.name,),
                )
                row = cur.fetchone()
        factor_id = int(row[0]) if row else 0
        diagnostics = load_diagnostics(self.data_dir, spec.name)
        plateau = diagnostics.get("parameter_plateau")
        if isinstance(plateau, Mapping):
            plateau = [dict(plateau)]
        elif not isinstance(plateau, list):
            plateau = []
        return {
            "factor": _factor_summary(factor_id, spec),
            "ic_stats": _records(diagnostics.get("ic_stats")),
            "decile_returns": _records(diagnostics.get("decile_returns")),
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
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 500))
        sql = (
            "SELECT r.run_id, r.strategy_id, r.params, r.status, r.result_path, "
            "r.metrics, r.created_at, s.name "
            "FROM backtest_run r "
            "LEFT JOIN strategy_config s ON s.strategy_id = r.strategy_id "
        )
        params: list[Any] = []
        if strategy_id is not None:
            sql += "WHERE r.strategy_id = %s "
            params.append(strategy_id)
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
    ) -> dict[str, Any]:
        payload = dict(overrides or {})
        rebalance = str(payload.pop("rebalance", "monthly"))
        with self._connection() as conn:
            stored = get_strategy(conn, strategy_id)
            if stored is None:
                raise NotFound(f"策略 {strategy_id} 不存在")
            try:
                settings = StrategyRunSettings.from_config(
                    stored.config,
                    start=_date_or_none(payload.pop("start", None)),
                    end=_date_or_none(payload.pop("end", None)),
                    **{key: value for key, value in payload.items() if value is not None},
                )
            except (TypeError, ValueError) as exc:
                raise ValueError(str(exc)) from exc
            run_params = _run_params(settings, rebalance)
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
        if run_id < 0:
            raise RuntimeError("backtest_run 插入未返回 run_id")
        thread = threading.Thread(
            target=self._execute_backtest,
            args=(run_id, strategy_id, settings, rebalance),
            name=f"backtest-{run_id}",
            daemon=True,
        )
        thread.start()
        return {"run_id": run_id, "status": "running"}

    def _execute_backtest(
        self,
        run_id: int,
        strategy_id: int,
        settings: StrategyRunSettings,
        rebalance: str,
    ) -> None:
        params = _run_params(settings, rebalance)
        strategy_name: str | None = None
        try:
            with self._connection() as conn:
                stored = get_strategy(conn, strategy_id)
                if stored is None:
                    raise NotFound(f"策略 {strategy_id} 不存在")
                strategy_name = stored.name
                backend = DefaultBackend(conn, self.data_dir)
                panels, meta, bars, benchmark = backend.backtest_inputs(
                    stored.config, settings.start, settings.end
                )
                strategy = ConfigurableStrategy(
                    stored.config,
                    factor_panels=panels,
                    meta=meta,
                )
            result = run_strategy_backtest(strategy, bars, benchmark, settings, rebalance=rebalance)
            payload = cast(dict[str, Any], jsonable(result.to_dict()))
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
        except Exception as exc:  # noqa: BLE001 - 后台任务失败落库，不抛出线程
            logger.exception("回测 {} 失败：{}", run_id, exc)
            error = {"error": f"{type(exc).__name__}: {exc}"}
            self._finish_run(
                run_id,
                "failed",
                error,
                params=params,
                strategy_id=strategy_id,
                strategy_name=strategy_name,
            )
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

    def _finish_run(
        self,
        run_id: int,
        status: str,
        metrics: Mapping[str, Any],
        result_path: str | None = None,
        *,
        params: Mapping[str, Any] | None = None,
        strategy_id: int | None = None,
        strategy_name: str | None = None,
    ) -> None:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE backtest_run SET status = %s, metrics = %s, result_path = %s "
                "WHERE run_id = %s",
                (
                    status,
                    json.dumps(jsonable(dict(metrics)), ensure_ascii=False),
                    result_path,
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

    def backtest_report(self, run_id: int) -> dict[str, Any]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT r.run_id, r.strategy_id, r.params, r.status, r.result_path, "
                "r.metrics, r.created_at, s.name "
                "FROM backtest_run r "
                "LEFT JOIN strategy_config s ON s.strategy_id = r.strategy_id "
                "WHERE r.run_id = %s",
                (run_id,),
            )
            row = cur.fetchone()
        if row is None:
            raise NotFound(f"回测 {run_id} 不存在")
        run = _backtest_row(row)
        payload = _read_json(Path(run["result_path"])) if run.get("result_path") else {}
        metrics = cast(dict[str, Any], payload.get("metrics", run.get("metrics") or {}))
        validation = payload.get("validation")
        return {
            "run": run,
            "metrics": metrics,
            "nav": payload.get("nav", []),
            "trades": payload.get("trades", []),
            "validation": validation if isinstance(validation, Mapping) else None,
        }

    # ---- 复盘 ----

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
                    trader_rows = cur.fetchall()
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
            return _limit_up_review(conn, trade_date)

    def top_traders_review(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            return _top_traders_review(conn, trade_date)

    def volume_review(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            return _volume_review(conn, trade_date, self.data_dir)

    def sentiment_review(self, trade_date: date) -> dict[str, Any]:
        with self._connection() as conn:
            return _sentiment_review(conn, trade_date, self.data_dir)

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

    def watchlist(self, trade_date: date | None = None) -> dict[str, Any]:
        with self._connection() as conn:
            return _build_watchlist(conn, self.data_dir, trade_date)

    def watchlist_add(self, symbol: str, note: str | None = None) -> dict[str, Any]:
        with self._connection() as conn:
            resolved = self._watch_symbol(conn, symbol)
            return _watchlist_add_item(conn, resolved, note)

    def watchlist_remove(self, symbol: str) -> dict[str, Any]:
        with self._connection() as conn:
            resolved = self._watch_symbol(conn, symbol)
            if not _watchlist_remove_item(conn, resolved):
                raise NotFound(f"自选股不存在：{resolved}")
            return {"symbol": resolved, "removed": True}

    def watchlist_import(self, text: str) -> dict[str, Any]:
        with self._connection() as conn:
            table = _load_symbol_table(conn, self.data_dir / "symbol_alias.csv")
            resolution = _resolve_import(text, table)
            added = _watchlist_add_many(conn, resolution.symbols)
            names = self._stock_names(conn, [*added["added"], *added["existing"]])
            return {
                "added": [{"symbol": s, "name": names.get(s, "")} for s in added["added"]],
                "existing": [{"symbol": s, "name": names.get(s, "")} for s in added["existing"]],
                "unknown": list(resolution.unknown),
                "ambiguous": list(resolution.ambiguous),
            }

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
        with self._connection() as conn, conn.cursor() as cur:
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
                (date.today(), capped),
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

    def lineage(self, strategy_id: int) -> dict[str, Any]:
        with self._connection() as conn:
            return self._lineage_payload(conn, strategy_id)

    def replay_lineage(
        self,
        strategy_id: int,
        data_snapshot_date: date | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            payload = self._lineage_payload(conn, strategy_id, snapshot_override=data_snapshot_date)
        assessment = _assess_replay(payload)
        return jsonable({**payload, **assessment})

    def _lineage_payload(
        self,
        conn: Connection,
        strategy_id: int,
        *,
        snapshot_override: date | None = None,
    ) -> dict[str, Any]:
        stored = get_strategy(conn, strategy_id)
        if stored is None:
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


# ---- 序列化工具 ----


def _run_params(settings: StrategyRunSettings, rebalance: str) -> dict[str, Any]:
    return {
        "start": settings.start.isoformat(),
        "end": settings.end.isoformat(),
        "rebalance": rebalance,
        "initial_cash": settings.initial_cash,
        "fee": settings.fee,
        "stamp": settings.stamp,
        "slippage": settings.slippage,
        "participation_cap": settings.participation_cap,
        "deal": settings.deal,
    }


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


def _strategy_summary(stored: StoredStrategy) -> dict[str, Any]:
    return {
        "strategy_id": stored.strategy_id,
        "name": stored.name,
        "version": stored.version,
        "status": stored.status,
        "config_hash": stored.config.config_hash,
    }


def _saved_strategy(saved: SavedStrategy) -> dict[str, Any]:
    return {
        "strategy_id": saved.strategy_id,
        "name": saved.name,
        "version": saved.version,
        "config_hash": saved.config_hash,
        "created": saved.created,
    }


def _strategy_detail(stored: StoredStrategy) -> dict[str, Any]:
    detail = _strategy_summary(stored)
    detail["config"] = stored.config.to_dict()
    detail["lineage"] = stored.lineage
    return jsonable(detail)


def _factor_row(row: Sequence[Any]) -> dict[str, Any]:
    return {
        "factor_id": int(row[0]),
        "name": str(row[1]),
        "category": str(row[2]),
        "func_name": str(row[3]),
        "version": int(row[6]),
        "status": str(row[7]),
        "params": jsonable(row[4]) if row[4] else {},
        "preprocess": jsonable(row[5]) if row[5] else [],
    }


def _factor_summary(factor_id: int, spec: FactorSpec) -> dict[str, Any]:
    return {
        "factor_id": factor_id,
        "name": spec.name,
        "category": spec.category,
        "func_name": spec.func_name,
        "version": spec.version,
        "status": spec.status,
        "params": spec.params,
        "preprocess": spec.preprocess,
    }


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
    if isinstance(metrics, Mapping) and metrics.get("error"):
        data["error"] = metrics["error"]
    return jsonable(data)


def _has_table(conn: Connection, name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{name}",))
        row = cur.fetchone()
    return bool(row and row[0])


def _latest_trade_date(conn: Connection) -> date:
    """报告默认取今天及之前最近的交易日（无日历时退回今天）。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(cal_date) FROM trade_calendar WHERE is_open AND cal_date <= %s",
            (date.today(),),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] is not None else date.today()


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
