"""告警规则（P1-4）：任务失败、日终链路异常、行情数据滞后。

规则参数存在 alert_rule.params，开关存在 enabled；评估结果统一走
emit_alert 写站内并（按订阅）外发。同名规则按 dedupe_key 当天只发一次。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from psycopg.connection import Connection
from psycopg.rows import dict_row

from quant.alerts.store import AlertEvent, emit_alert
from quant.core.db import require_row
from quant.data.calendar import latest_trade_date
from quant.notify.router import NotifyRouter

RULE_DEFAULTS = (
    {
        "rule_key": "task_failure",
        "name": "任务失败",
        "kind": "task",
        "severity": "warning",
        "params": {"window_hours": 24},
    },
    {
        "rule_key": "pipeline_issue",
        "name": "日终链路降级/失败",
        "kind": "system",
        "severity": "critical",
        "params": {"max_running_hours": 6},
    },
    {
        "rule_key": "data_stale",
        "name": "行情数据滞后",
        "kind": "data_quality",
        "severity": "warning",
        "params": {"max_lag_days": 1},
    },
    {
        "rule_key": "social_surge",
        "name": "舆情热度异动",
        "kind": "social",
        "severity": "info",
        "params": {"min_posts": 5, "top_n": 3},
    },
)


def load_rules(conn: Connection) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT rule_key, name, kind, severity, enabled, params, updated_at "
            "FROM alert_rule ORDER BY rule_key"
        )
        rows = cur.fetchall()
    return [
        {
            "rule_key": str(row["rule_key"]),
            "name": str(row["name"]),
            "kind": str(row["kind"]),
            "severity": str(row["severity"]),
            "enabled": bool(row["enabled"]),
            "params": dict(row["params"] or {}),
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]


def set_rule_enabled(conn: Connection, rule_key: str, enabled: bool) -> dict[str, Any] | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "UPDATE alert_rule SET enabled = %s, updated_at = now() "
            "WHERE rule_key = %s "
            "RETURNING rule_key, name, kind, severity, enabled, params, updated_at",
            (enabled, rule_key),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "rule_key": str(row["rule_key"]),
        "name": str(row["name"]),
        "kind": str(row["kind"]),
        "severity": str(row["severity"]),
        "enabled": bool(row["enabled"]),
        "params": dict(row["params"] or {}),
        "updated_at": row["updated_at"],
    }


def evaluate_rules(
    conn: Connection,
    *,
    router: NotifyRouter | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    rules = {rule["rule_key"]: rule for rule in load_rules(conn)}
    candidates: list[tuple[dict[str, Any], AlertEvent, str]] = []
    if (rule := rules.get("task_failure")) and rule["enabled"]:
        candidates.extend(_task_failures(conn, rule))
    if (rule := rules.get("pipeline_issue")) and rule["enabled"]:
        candidates.extend(_pipeline_issues(conn, rule))
    if (rule := rules.get("data_stale")) and rule["enabled"]:
        candidates.extend(_stale_data(conn, rule, today))
    if (rule := rules.get("social_surge")) and rule["enabled"]:
        candidates.extend(_social_surges(conn, rule))
    emitted = 0
    for _rule, event, key in candidates:
        if emit_alert(conn, event, dedupe_key=key, router=router) is not None:
            emitted += 1
    return {"evaluated": len(candidates), "emitted": emitted, "skipped": len(candidates) - emitted}


def _task_failures(conn: Connection, rule: dict[str, Any]) -> list[tuple]:
    hours = int(rule["params"].get("window_hours") or 24)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT task_id, name, kind, error, created_at
            FROM task_run
            WHERE status = 'failed' AND created_at >= now() - (%s * interval '1 hour')
            ORDER BY task_id DESC LIMIT 20
            """,
            (hours,),
        )
        rows = cur.fetchall()
    result = []
    for row in rows:
        title = f"任务失败：{row['name']}"
        body = row["error"] or "任务执行失败，未记录错误详情"
        event = AlertEvent(
            kind=rule["kind"],
            severity=rule["severity"],
            source="task_run",
            source_ref=str(row["task_id"]),
            title=title,
            body=body,
            payload={"task_id": int(row["task_id"]), "kind": str(row["kind"])},
        )
        result.append((rule, event, f"rule:task_failure:{row['task_id']}"))
    return result


def _pipeline_issues(conn: Connection, rule: dict[str, Any]) -> list[tuple]:
    max_running = int(rule["params"].get("max_running_hours") or 6)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT run_id, trade_date, status, error, steps,
                   started_at < now() - (%s * interval '1 hour') AS stale_running
            FROM pipeline_run
            ORDER BY started_at DESC NULLS LAST, run_id DESC
            LIMIT 1
            """,
            (max_running,),
        )
        row = cur.fetchone()
    if row is None:
        return []
    status = str(row["status"])
    if status == "running" and row["stale_running"]:
        event = AlertEvent(
            kind=rule["kind"],
            severity=rule["severity"],
            source="pipeline_run",
            source_ref=str(row["run_id"]),
            trade_date=row["trade_date"],
            title=f"日终链路疑似中断：{row['trade_date']}",
            body=f"链路已 running 超过 {max_running} 小时，请检查任务中心或重新触发。",
            payload={"run_id": int(row["run_id"]), "status": status},
        )
        return [(rule, event, f"rule:pipeline_issue:{row['run_id']}")]
    if status not in ("degraded", "failed"):
        return []
    label = "失败" if status == "failed" else "降级"
    title = f"日终链路{label}：{row['trade_date']}"
    steps = row["steps"] or []
    failed = [str(step.get("name")) for step in steps if str(step.get("status")) == "failed"]
    body = row["error"] or (f"失败步骤：{'、'.join(failed)}" if failed else "链路以降级状态结束")
    event = AlertEvent(
        kind=rule["kind"],
        severity=rule["severity"],
        source="pipeline_run",
        source_ref=str(row["run_id"]),
        trade_date=row["trade_date"],
        title=title,
        body=body,
        payload={"run_id": int(row["run_id"]), "status": status},
    )
    return [(rule, event, f"rule:pipeline_issue:{row['run_id']}")]


def _stale_data(conn: Connection, rule: dict[str, Any], today: date | None) -> list[tuple]:
    max_lag = int(rule["params"].get("max_lag_days") or 1)
    try:
        calendar_day = latest_trade_date(conn, today)
    except ValueError:
        return []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(trade_date) FROM pipeline_run "
            "WHERE status IN ('done', 'degraded', 'running')"
        )
        row = cur.fetchone()
        run_date = row[0] if row else None
        if run_date is None:
            return []
        cur.execute(
            "SELECT count(*) FROM trade_calendar "
            "WHERE is_open AND cal_date > %s AND cal_date <= %s",
            (run_date, calendar_day),
        )
        lag = int(require_row(cur.fetchone())[0] or 0)
    if lag <= max_lag:
        return []
    event = AlertEvent(
        kind=rule["kind"],
        severity=rule["severity"],
        source="pipeline_run",
        source_ref=calendar_day.isoformat(),
        trade_date=calendar_day,
        title=f"行情数据落后 {lag} 个交易日",
        body=f"最近成功链路数据日 {run_date}，目标交易日 {calendar_day}，请补跑日终链路。",
        payload={"run_trade_date": run_date.isoformat(), "lag_days": lag},
    )
    return [(rule, event, f"rule:data_stale:{calendar_day.isoformat()}")]


def _social_surges(conn: Connection, rule: dict[str, Any]) -> list[tuple]:
    """最新信号日的异动个股汇总成一条站内提醒（一天最多一条）。"""
    top_n = max(1, int(rule["params"].get("top_n") or 3))
    min_posts = int(rule["params"].get("min_posts") or 5)
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('social_stock_daily')")
        if require_row(cur.fetchone())[0] is None:
            return []
        cur.execute(
            "SELECT max(trade_date) FROM social_stock_daily WHERE surge AND posts >= %s",
            (min_posts,),
        )
        day = require_row(cur.fetchone())[0]
        if day is None:
            return []
        cur.execute(
            "SELECT symbol, name, posts, heat_change, heat_z FROM social_stock_daily "
            "WHERE trade_date = %s AND surge AND posts >= %s "
            "ORDER BY heat DESC LIMIT %s",
            (day, min_posts, top_n),
        )
        rows = cur.fetchall()
    if not rows:
        return []
    labels = [
        f"{name or symbol}（{symbol}，{posts} 帖"
        + (f"，环比 {change:+.0%}" if change is not None else "")
        + "）"
        for symbol, name, posts, change, _z in rows
    ]
    event = AlertEvent(
        kind=rule["kind"],
        severity=rule["severity"],
        source="social_stock_daily",
        source_ref=day.isoformat(),
        trade_date=day,
        title=f"舆情热度异动：{day}",
        body="、".join(labels) + "；热度明显放大，留意分歧或主线发酵。",
        payload={
            "date": day.isoformat(),
            "symbols": [str(row[0]) for row in rows],
        },
    )
    return [(rule, event, f"rule:social_surge:{day.isoformat()}")]
