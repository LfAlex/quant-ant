"""策略健康监控（P0-2）：回撤、近 20 日超额、信号胜率衰减三路体检。

口径：
- 数据来源都是已落库的模拟组合净值与 `strategy_signal.hit_summary`，不重算行情；
- 每日体检结果写 `strategy_health`（每策略一行，覆盖最新），异常经 `alert_event`
  进站内提醒，并按 `notify_routes` 推送到外部渠道；
- 告警按「策略+级别+体检日」去重，同日重复执行不会重复打扰。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from psycopg.connection import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from quant.alerts.store import AlertEvent, emit_alert
from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.notify.router import NotifyRouter

HIT_HORIZON = "5"


@dataclass(frozen=True)
class HealthSettings:
    drawdown_watch: float = -0.10
    drawdown_alert: float = -0.18
    excess_watch: float = -0.05
    excess_alert: float = -0.10
    decay_watch: float = 0.75
    decay_alert: float = 0.50
    excess_window: int = 20
    recent_signal_days: int = 10
    baseline_signal_days: int = 60
    min_recent_samples: int = 10
    min_baseline_samples: int = 30

    def __post_init__(self) -> None:
        if self.drawdown_alert > self.drawdown_watch:
            raise ValueError("回撤告警线必须比观察线更深")
        if self.excess_alert > self.excess_watch:
            raise ValueError("超额告警线必须比观察线更低")
        if self.decay_alert > self.decay_watch:
            raise ValueError("衰减告警比必须小于观察比")


@dataclass(frozen=True)
class NavPoint:
    trade_date: date
    nav: float
    benchmark_nav: float | None
    drawdown: float


def _load_nav(conn: Connection, portfolio_id: int) -> list[NavPoint]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, nav, benchmark_nav, drawdown
            FROM paper_portfolio_nav WHERE portfolio_id = %s ORDER BY trade_date
            """,
            (portfolio_id,),
        )
        return [
            NavPoint(
                row[0],
                float(row[1]),
                None if row[2] is None else float(row[2]),
                float(row[3] or 0.0),
            )
            for row in cur.fetchall()
        ]


def _hit_rates(
    conn: Connection,
    strategy_id: int,
    *,
    since: date,
    recent_days: int,
) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT trade_date,
                   count(*) FILTER (
                     WHERE hit_summary->'horizons'->%s->>'status' = 'hit'
                   ) AS hits,
                   count(*) FILTER (
                     WHERE hit_summary->'horizons'->%s->>'status' = 'miss'
                   ) AS misses
            FROM strategy_signal
            WHERE strategy_id = %s AND trade_date >= %s AND hit_summary IS NOT NULL
            GROUP BY trade_date
            ORDER BY trade_date
            """,
            (HIT_HORIZON, HIT_HORIZON, strategy_id, since),
        )
        rows = cur.fetchall()

    def rate(items: list[dict[str, Any]]) -> dict[str, Any]:
        hits = sum(int(item["hits"] or 0) for item in items)
        misses = sum(int(item["misses"] or 0) for item in items)
        total = hits + misses
        return {
            "hits": hits,
            "misses": misses,
            "samples": total,
            "rate": hits / total if total else None,
        }

    baseline = rate(rows)
    recent = rate(rows[-recent_days:] if rows else [])
    ratio = None
    if (
        recent["rate"] is not None
        and baseline["rate"] is not None
        and baseline["rate"] > 0
        and recent["samples"] > 0
    ):
        ratio = recent["rate"] / baseline["rate"]
    return {"recent": recent, "baseline": baseline, "ratio": ratio}


def _backtest_annualized(conn: Connection, strategy_id: int) -> float | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT metrics->>'annualized_return' FROM backtest_run
            WHERE strategy_id = %s AND status = 'done' AND metrics IS NOT NULL
            ORDER BY run_id DESC LIMIT 1
            """,
            (strategy_id,),
        )
        row = cur.fetchone()
    if row is None or row[0] is None:
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def _excess_return(nav: list[NavPoint], window: int) -> float | None:
    if len(nav) < window + 1:
        return None
    head, tail = nav[-window - 1], nav[-1]
    if head.nav <= 0 or tail.nav <= 0:
        return None
    if head.benchmark_nav is None or tail.benchmark_nav is None or head.benchmark_nav <= 0:
        return None
    return tail.nav / head.nav - tail.benchmark_nav / head.benchmark_nav


def evaluate_health_metrics(
    nav: list[NavPoint],
    hits: dict[str, Any],
    *,
    backtest_annualized: float | None,
    settings: HealthSettings,
) -> dict[str, Any]:
    """纯函数：把净值与胜率统计折算为指标、状态与原因。"""
    metrics: dict[str, Any] = {
        "nav_days": len(nav),
        "latest_drawdown": nav[-1].drawdown if nav else None,
        "max_drawdown": min((point.drawdown for point in nav), default=None),
        "excess_return_20d": _excess_return(nav, settings.excess_window),
        "hit_rate_recent": hits["recent"]["rate"],
        "hit_rate_baseline": hits["baseline"]["rate"],
        "hit_rate_recent_samples": hits["recent"]["samples"],
        "hit_rate_baseline_samples": hits["baseline"]["samples"],
        "hit_decay_ratio": hits["ratio"],
        "backtest_annualized": backtest_annualized,
    }
    reasons: list[str] = []
    severity = "ok"
    penalty = 0.0

    def bump(level: str) -> None:
        nonlocal severity
        order = {"ok": 0, "watch": 1, "alert": 2}
        if order[level] > order[severity]:
            severity = level

    drawdown = metrics["latest_drawdown"]
    if drawdown is not None:
        if drawdown <= settings.drawdown_alert:
            bump("alert")
            penalty += 40
            limit = settings.drawdown_alert * 100
            reasons.append(f"当前回撤 {drawdown * 100:.1f}%，已跌破 {limit:.0f}% 告警线")
        elif drawdown <= settings.drawdown_watch:
            bump("watch")
            penalty += 20
            reasons.append(
                f"当前回撤 {drawdown * 100:.1f}%，进入 {settings.drawdown_watch * 100:.0f}% 观察区"
            )

    excess = metrics["excess_return_20d"]
    if excess is not None:
        if excess <= settings.excess_alert:
            bump("alert")
            penalty += 30
            reasons.append(f"近 {settings.excess_window} 日跑输基准 {abs(excess) * 100:.1f}%")
        elif excess <= settings.excess_watch:
            bump("watch")
            penalty += 15
            reasons.append(f"近 {settings.excess_window} 日小幅跑输基准 {abs(excess) * 100:.1f}%")

    ratio = metrics["hit_decay_ratio"]
    recent, baseline = hits["recent"], hits["baseline"]
    if (
        ratio is not None
        and recent["samples"] >= settings.min_recent_samples
        and baseline["samples"] >= settings.min_baseline_samples
    ):
        if ratio <= settings.decay_alert:
            bump("alert")
            penalty += 30
            reasons.append(
                f"近 {settings.recent_signal_days} 个信号日胜率 {recent['rate'] * 100:.0f}%"
                f"（基线 {baseline['rate'] * 100:.0f}%），信号明显衰减"
            )
        elif ratio <= settings.decay_watch:
            bump("watch")
            penalty += 15
            reasons.append(
                f"近 {settings.recent_signal_days} 个信号日胜率 {recent['rate'] * 100:.0f}%"
                f"（基线 {baseline['rate'] * 100:.0f}%），信号走弱"
            )
    else:
        metrics["hit_decay_note"] = "样本不足，未判定信号衰减"

    if not reasons:
        reasons.append("回撤、超额与信号胜率均在正常范围")
    metrics = jsonable(metrics)
    return {
        "status": severity,
        "score": max(0.0, min(100.0, 100.0 - penalty)),
        "metrics": metrics,
        "reasons": reasons,
    }


def _upsert_health(
    conn: Connection,
    *,
    strategy_id: int,
    portfolio_id: int,
    as_of: date,
    verdict: dict[str, Any],
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO strategy_health
              (strategy_id, portfolio_id, as_of, status, score, metrics, reasons, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (strategy_id) DO UPDATE SET
              portfolio_id = EXCLUDED.portfolio_id,
              as_of = EXCLUDED.as_of,
              status = EXCLUDED.status,
              score = EXCLUDED.score,
              metrics = EXCLUDED.metrics,
              reasons = EXCLUDED.reasons,
              updated_at = now()
            """,
            (
                strategy_id,
                portfolio_id,
                as_of,
                verdict["status"],
                verdict["score"],
                Jsonb(verdict["metrics"]),
                Jsonb(verdict["reasons"]),
            ),
        )


def _active_portfolios(conn: Connection) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT s.strategy_id, s.name, p.portfolio_id
            FROM strategy_config s
            JOIN paper_portfolio p ON p.strategy_id = s.strategy_id
            WHERE s.status = 'active' AND p.status = 'active'
            ORDER BY s.name
            """
        )
        return [dict(row) for row in cur.fetchall()]


def evaluate_strategy_health(
    conn: Connection,
    *,
    settings: HealthSettings | None = None,
    router: NotifyRouter | None = None,
) -> dict[str, Any]:
    """体检全部启用策略：落库 + 生成站内/外部告警，返回汇总。"""
    settings = settings or HealthSettings()
    rows = _active_portfolios(conn)
    statuses = {"ok": 0, "watch": 0, "alert": 0}
    emitted = 0
    evaluated = 0
    for row in rows:
        strategy_id = int(row["strategy_id"])
        portfolio_id = int(row["portfolio_id"])
        nav = _load_nav(conn, portfolio_id)
        if len(nav) < 2:
            logger.info("策略 {} 净值不足，跳过健康体检", row["name"])
            continue
        as_of = nav[-1].trade_date
        since = as_of - _window_days(settings.baseline_signal_days)
        hits = _hit_rates(conn, strategy_id, since=since, recent_days=settings.recent_signal_days)
        verdict = evaluate_health_metrics(
            nav,
            hits,
            backtest_annualized=_backtest_annualized(conn, strategy_id),
            settings=settings,
        )
        _upsert_health(
            conn,
            strategy_id=strategy_id,
            portfolio_id=portfolio_id,
            as_of=as_of,
            verdict=verdict,
        )
        evaluated += 1
        statuses[verdict["status"]] += 1
        if verdict["status"] != "ok":
            severity = "critical" if verdict["status"] == "alert" else "warning"
            label = "告警" if verdict["status"] == "alert" else "观察"
            alert_id = emit_alert(
                conn,
                AlertEvent(
                    kind="strategy_health",
                    severity=severity,
                    source="strategy",
                    source_ref=str(strategy_id),
                    trade_date=as_of,
                    title=f"策略健康{label}：{row['name']}（{verdict['score']:.0f} 分）",
                    body="\n".join(verdict["reasons"]),
                    payload={
                        "strategy_id": strategy_id,
                        "portfolio_id": portfolio_id,
                        "status": verdict["status"],
                        "score": verdict["score"],
                        "metrics": verdict["metrics"],
                    },
                ),
                dedupe_key=f"strategy_health:{strategy_id}:{verdict['status']}:{as_of.isoformat()}",
                router=router,
            )
            if alert_id is not None:
                emitted += 1
    return {
        "evaluated": evaluated,
        "ok": statuses["ok"],
        "watch": statuses["watch"],
        "alert": statuses["alert"],
        "alerts_emitted": emitted,
    }


def _window_days(trading_days: int) -> timedelta:
    # 60 个交易日约合 90 个自然日；多取一些避免节假日误伤基线样本。
    return timedelta(days=int(trading_days * 1.7) + 10)
