"""每日简报聚合（P0-3）。

一次取齐首页四块信息：市场一句话、组合/策略状态、任务/数据状态、今日待办。
数据全部来自本地表与本地 Parquet，只读、不改库。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

from psycopg.connection import Connection
from psycopg.rows import dict_row

from quant.core.db import require_row
from quant.market_review import market_overview

SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
HEALTH_ORDER = {"alert": 0, "watch": 1, "ok": 2}


def build_daily_brief(
    conn: Connection,
    data_dir: str,
    *,
    today: date | None = None,
) -> dict[str, Any]:
    trade_date = _calendar_trade_date(conn, today or date.today())
    market = _market_section(conn, data_dir, trade_date)
    portfolios = _portfolio_section(conn)
    health = _health_section(conn)
    pipeline = _pipeline_section(conn, trade_date)
    alerts = _alert_section(conn)
    todos = _todos(
        market=market,
        health=health,
        pipeline=pipeline,
        alerts=alerts,
    )
    return {
        "trade_date": trade_date.isoformat(),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "market": market,
        "portfolios": portfolios,
        "health": health,
        "pipeline": pipeline,
        "alerts": alerts,
        "todos": todos,
    }


def _calendar_trade_date(conn: Connection, today: date) -> date:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(cal_date) FROM trade_calendar WHERE is_open AND cal_date <= %s",
            (today,),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] else today


def _market_section(conn: Connection, data_dir: str, trade_date: date) -> dict[str, Any]:
    overview = market_overview(conn, trade_date, data_dir)
    indexes = overview.get("indexes") or []
    breadth = overview.get("breadth") or {}
    limits = overview.get("limit_stats") or {}
    sentiment = overview.get("sentiment") or {}
    return {
        "empty": bool(overview.get("empty")),
        "headline": _headline(indexes, breadth, limits, sentiment),
        "indexes": [
            {"name": item.get("name"), "pct_change": item.get("pct_change")} for item in indexes
        ],
        "breadth": breadth,
        "limit_stats": limits,
        "stage": sentiment.get("stage"),
        "trend": sentiment.get("trend"),
        "thermometer": sentiment.get("thermometer"),
    }


def _headline(
    indexes: list[dict[str, Any]],
    breadth: dict[str, Any],
    limits: dict[str, Any],
    sentiment: dict[str, Any],
) -> str:
    parts: list[str] = []
    if indexes:
        first = indexes[0]
        pct = first.get("pct_change")
        if pct is not None:
            parts.append(f"{first.get('name') or '指数'} {pct:+.2f}%")
    up = int(breadth.get("up") or 0)
    down = int(breadth.get("down") or 0)
    if up + down:
        parts.append(f"涨 {up} / 跌 {down}")
    if not parts:
        return "暂无行情数据"
    stage = sentiment.get("stage")
    thermometer = _float(sentiment.get("thermometer"))
    if stage and thermometer is not None:
        parts.append(f"情绪{stage}（{thermometer:.0f} 分）")
    elif stage:
        parts.append(f"情绪{stage}")
    if limits.get("limit_up"):
        parts.append(f"涨停 {int(limits['limit_up'])} 家")
    return "，".join(parts)


def _portfolio_section(conn: Connection) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            WITH ranked AS (
                SELECT portfolio_id, trade_date, nav, drawdown,
                       row_number() OVER (
                           PARTITION BY portfolio_id ORDER BY trade_date DESC
                       ) AS rn
                FROM paper_portfolio_nav
            )
            SELECT p.portfolio_id, p.strategy_id, p.name,
                   latest.trade_date, latest.nav, previous.nav AS prev_nav,
                   latest.drawdown
            FROM paper_portfolio p
            LEFT JOIN ranked latest
              ON latest.portfolio_id = p.portfolio_id AND latest.rn = 1
            LEFT JOIN ranked previous
              ON previous.portfolio_id = p.portfolio_id AND previous.rn = 2
            WHERE p.status = 'active'
            ORDER BY p.portfolio_id
            """
        )
        rows = cur.fetchall()
    items = []
    for row in rows:
        nav = _float(row["nav"])
        prev = _float(row["prev_nav"])
        day_return = nav / prev - 1 if nav is not None and prev else None
        items.append(
            {
                "portfolio_id": int(row["portfolio_id"]),
                "strategy_id": int(row["strategy_id"]),
                "name": str(row["name"]),
                "as_of": row["trade_date"],
                "nav": nav,
                "day_return": day_return,
                "drawdown": _float(row["drawdown"]),
            }
        )
    changes = [item["day_return"] for item in items if item["day_return"] is not None]
    drawdowns = [item["drawdown"] for item in items if item["drawdown"] is not None]
    return {
        "count": len(items),
        "avg_day_return": sum(changes) / len(changes) if changes else None,
        "worst_drawdown": min(drawdowns) if drawdowns else None,
        "items": items,
    }


def _health_section(conn: Connection) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT sh.strategy_id, sc.name AS strategy_name, sh.portfolio_id,
                   sh.status, sh.score, sh.as_of, sh.reasons
            FROM strategy_health sh
            LEFT JOIN strategy_config sc ON sc.strategy_id = sh.strategy_id
            """
        )
        rows = cur.fetchall()
    items = [
        {
            "strategy_id": int(row["strategy_id"]),
            "strategy_name": str(row["strategy_name"] or ""),
            "portfolio_id": int(row["portfolio_id"]) if row["portfolio_id"] is not None else None,
            "status": str(row["status"]),
            "score": _float(row["score"]),
            "as_of": row["as_of"],
            "reasons": [str(reason) for reason in (row["reasons"] or [])],
        }
        for row in rows
    ]
    items.sort(key=lambda item: (HEALTH_ORDER.get(item["status"], 9), item["score"] or 0))
    counts = {"ok": 0, "watch": 0, "alert": 0}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"counts": counts, "items": items}


def _pipeline_section(conn: Connection, trade_date: date) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT run_id, trade_date, status, steps, error, started_at, finished_at
            FROM pipeline_run
            ORDER BY started_at DESC, run_id DESC
            LIMIT 1
            """
        )
        row = cur.fetchone()
        cur.execute(
            "SELECT count(*) AS n FROM task_run "
            "WHERE status = 'failed' AND created_at >= now() - interval '24 hours'"
        )
        failed_tasks = int(require_row(cur.fetchone())["n"] or 0)
        lag_days = 0
        if row is not None and row["trade_date"] < trade_date:
            cur.execute(
                "SELECT count(*) AS n FROM trade_calendar "
                "WHERE is_open AND cal_date > %s AND cal_date <= %s",
                (row["trade_date"], trade_date),
            )
            lag_days = int(require_row(cur.fetchone())["n"] or 0)
    if row is None:
        return {
            "latest": None,
            "warn_steps": [],
            "failed_steps": [],
            "lag_days": 0,
            "failed_tasks_24h": failed_tasks,
        }
    steps = _steps(row["steps"])
    warn_steps = [str(step.get("name")) for step in steps if str(step.get("status")) == "warn"]
    failed_steps = [str(step.get("name")) for step in steps if str(step.get("status")) == "failed"]
    return {
        "latest": {
            "run_id": int(row["run_id"]),
            "trade_date": row["trade_date"],
            "status": str(row["status"]),
            "error": row["error"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        },
        "warn_steps": warn_steps,
        "failed_steps": failed_steps,
        "lag_days": lag_days,
        "failed_tasks_24h": failed_tasks,
    }


def _steps(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _alert_section(conn: Connection) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT count(*) AS total, "
            "count(*) FILTER (WHERE kind <> 'strategy_health') AS other "
            "FROM alert_event WHERE read_at IS NULL"
        )
        counts = require_row(cur.fetchone())
        cur.execute(
            """
            SELECT alert_id, kind, severity, title, created_at
            FROM alert_event
            WHERE read_at IS NULL
            ORDER BY CASE severity
                       WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2
                     END, created_at DESC
            LIMIT 5
            """
        )
        rows = cur.fetchall()
    return {
        "unread": int(counts["total"] or 0),
        "unread_other": int(counts["other"] or 0),
        "items": [
            {
                "alert_id": int(row["alert_id"]),
                "kind": str(row["kind"]),
                "severity": str(row["severity"]),
                "title": str(row["title"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ],
    }


def _todos(
    *,
    market: dict[str, Any],
    health: dict[str, Any],
    pipeline: dict[str, Any],
    alerts: dict[str, Any],
) -> list[dict[str, Any]]:
    todos: list[dict[str, Any]] = []

    for item in health["items"]:
        if item["status"] == "alert":
            reason = item["reasons"][0] if item["reasons"] else f"健康分 {item['score']}"
            link = f"/portfolio?id={item['portfolio_id']}" if item["portfolio_id"] else "/portfolio"
            todos.append(
                {
                    "todo_id": f"health-alert-{item['strategy_id']}",
                    "severity": "critical",
                    "text": f"策略「{item['strategy_name']}」健康告警：{reason}",
                    "link": link,
                }
            )
        elif item["status"] == "watch":
            reason = item["reasons"][0] if item["reasons"] else f"健康分 {item['score']}"
            link = f"/portfolio?id={item['portfolio_id']}" if item["portfolio_id"] else "/portfolio"
            todos.append(
                {
                    "todo_id": f"health-watch-{item['strategy_id']}",
                    "severity": "warning",
                    "text": f"策略「{item['strategy_name']}」进入观察：{reason}",
                    "link": link,
                }
            )

    latest = pipeline["latest"]
    if latest is not None:
        if latest["status"] == "failed":
            detail = latest["error"] or "未知错误"
            todos.append(
                {
                    "todo_id": "pipeline-failed",
                    "severity": "critical",
                    "text": f"{latest['trade_date']} 日终链路失败：{detail}",
                    "link": "/tasks",
                }
            )
        elif latest["status"] == "degraded" or pipeline["warn_steps"]:
            names = "、".join(pipeline["warn_steps"]) or "部分步骤"
            todos.append(
                {
                    "todo_id": "pipeline-warn",
                    "severity": "warning",
                    "text": f"{latest['trade_date']} 日终链路带警告：{names}",
                    "link": "/tasks",
                }
            )
        if latest["status"] == "done" and pipeline["lag_days"] > 0:
            todos.append(
                {
                    "todo_id": "pipeline-lag",
                    "severity": "warning",
                    "text": f"数据落后 {pipeline['lag_days']} 个交易日，建议补跑日终链路",
                    "link": "/tasks",
                }
            )
    elif market["empty"]:
        todos.append(
            {
                "todo_id": "pipeline-missing",
                "severity": "warning",
                "text": "尚无日终链路运行记录，行情与信号可能未就绪",
                "link": "/tasks",
            }
        )

    if market["empty"]:
        todos.append(
            {
                "todo_id": "market-empty",
                "severity": "warning",
                "text": "最新交易日行情数据未就绪",
                "link": "/market",
            }
        )

    if alerts["unread_other"] > 0:
        todos.append(
            {
                "todo_id": "alerts-unread",
                "severity": "info",
                "text": f"另有 {alerts['unread_other']} 条未读提醒待处理",
                "link": "/alerts",
            }
        )

    if pipeline["failed_tasks_24h"] > 0:
        todos.append(
            {
                "todo_id": "tasks-failed",
                "severity": "warning",
                "text": f"过去 24 小时有 {pipeline['failed_tasks_24h']} 个任务失败",
                "link": "/tasks",
            }
        )

    todos.sort(key=lambda item: SEVERITY_ORDER.get(str(item["severity"]), 9))
    if not todos:
        return [
            {
                "todo_id": "all-clear",
                "severity": "info",
                "text": "今日没有待办，盯住策略健康即可",
                "link": None,
            }
        ]
    return todos


def _float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
