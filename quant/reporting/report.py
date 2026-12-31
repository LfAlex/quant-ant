"""周报/月报数据组装（票 39）。

只读本地 PG 表与 Parquet：市场回顾复用 market_review，策略表现/持仓变动来自
strategy_config / backtest_run / strategy_signal，因子排名来自 factor_lifecycle_log。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from psycopg.connection import Connection

from quant.core.jsonutil import jsonable
from quant.market_review import limit_up_review, market_overview
from quant.strategy.origin import factor_origin_payload, strategy_origin_payload

REPORT_KINDS = ("weekly", "monthly")
KIND_LABELS = {"weekly": "周报", "monthly": "月报"}

STRATEGY_LIMIT = 20
FACTOR_LIMIT = 15


class ReportError(Exception):
    """报表生成失败（结构化返回给前端）。"""

    code = "report_error"


def period_bounds(kind: str, trade_date: date) -> tuple[date, date]:
    if kind == "weekly":
        return trade_date - timedelta(days=trade_date.weekday()), trade_date
    if kind == "monthly":
        return trade_date.replace(day=1), trade_date
    raise ReportError(f"未知报表类型 {kind!r}，可选：{list(REPORT_KINDS)}")


def build_report(
    conn: Connection,
    data_dir: Path | str,
    kind: str,
    trade_date: date,
) -> dict[str, Any]:
    start, end = period_bounds(kind, trade_date)
    market = market_overview(conn, end, data_dir)
    limit_stats = limit_up_review(conn, end, window=5)
    strategies = strategy_performance(conn)
    changes = signal_changes(conn, start, end, strategies)
    factors = factor_ranking(conn)
    snapshot = data_snapshot(conn, end)

    return jsonable(
        {
            "kind": kind,
            "label": KIND_LABELS[kind],
            "period": {"start": start.isoformat(), "end": end.isoformat()},
            "generated_for": end.isoformat(),
            "data_snapshot_date": snapshot,
            "market": {
                "indexes": market["indexes"],
                "breadth": market["breadth"],
                "limit_stats": market["limit_stats"],
                "sentiment": market["sentiment"],
                "curve": limit_stats["curve"],
            },
            "strategies": strategies,
            "changes": changes,
            "factors": factors,
            "disclaimer": (
                "本报告由 quant-ant 基于本地历史数据自动生成，仅用于个人研究复盘，"
                "不构成任何投资建议；历史回测收益不代表未来表现。"
            ),
        }
    )


def strategy_performance(conn: Connection) -> list[dict[str, Any]]:
    """最新 active 版本 + 该版本最近一次回测指标（无回测则为 None）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (name) strategy_id, name, version,
                   origin, last_editor, config, ai_campaign_id, ai_trial_id
            FROM strategy_config
            WHERE status = 'active'
            ORDER BY name, version DESC
            """
        )
        configs = cur.fetchall()
        cur.execute("SELECT name FROM factor_registry WHERE source_type = 'ai'")
        ai_names = {str(row[0]) for row in cur.fetchall()}
    rows: list[dict[str, Any]] = []
    for strategy_id, name, version, origin, last_editor, config, campaign, trial in configs:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT run_id, status, metrics, params, created_at
                FROM backtest_run
                WHERE strategy_id = %s AND status = 'done'
                ORDER BY created_at DESC LIMIT 1
                """,
                (strategy_id,),
            )
            run = cur.fetchone()
        metrics = dict(run[2] or {}) if run else None
        params = dict(run[3] or {}) if run else {}
        rows.append(
            {
                "strategy_id": strategy_id,
                "name": name,
                "version": version,
                "metrics": metrics,
                "params": params,
                "run_id": run[0] if run else None,
                **strategy_origin_payload(
                    config=config or {},
                    origin=origin,
                    last_editor=last_editor,
                    ai_campaign_id=campaign,
                    ai_trial_id=trial,
                    ai_factor_names=ai_names,
                ),
            }
        )
    return rows


def signal_changes(
    conn: Connection,
    start: date,
    end: date,
    strategies: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """本期信号与上一期最后交易日的差异（新增/移出/本期天数）。"""
    results: list[dict[str, Any]] = []
    for strategy in strategies:
        strategy_id = strategy["strategy_id"]
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT trade_date, symbol
                FROM strategy_signal
                WHERE strategy_id = %s AND trade_date BETWEEN %s AND %s
                ORDER BY trade_date
                """,
                (strategy_id, start, end),
            )
            period_rows = cur.fetchall()
            cur.execute(
                """
                SELECT trade_date, symbol
                FROM strategy_signal
                WHERE strategy_id = %s AND trade_date < %s
                ORDER BY trade_date DESC LIMIT 200
                """,
                (strategy_id, start),
            )
            previous_rows = cur.fetchall()

        dates = sorted({row[0] for row in period_rows})
        latest = dates[-1] if dates else None
        current = {row[1] for row in period_rows if row[0] == latest} if latest else set()
        previous_day = previous_rows[0][0] if previous_rows else None
        previous = (
            {row[1] for row in previous_rows if row[0] == previous_day} if previous_day else set()
        )
        results.append(
            {
                "strategy_id": strategy_id,
                "name": strategy["name"],
                "version": strategy["version"],
                "days": len(dates),
                "signal_count": len(period_rows),
                "latest_date": latest.isoformat() if latest else None,
                "previous_date": previous_day.isoformat() if previous_day else None,
                "added": sorted(current - previous),
                "removed": sorted(previous - current),
                "current": sorted(current),
            }
        )
    return results


def factor_ranking(conn: Connection) -> list[dict[str, Any]]:
    """按最近一个月 RankIC 排序的因子表现（数据来自生命周期月度任务）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT factor_name, max(as_of) AS last_as_of
            FROM factor_lifecycle_log
            GROUP BY factor_name
            """
        )
        latest = {row[0]: row[1] for row in cur.fetchall()}
        cur.execute(
            "SELECT name, source_type FROM factor_registry WHERE name = ANY(%s)",
            (list(latest),),
        )
        sources = {str(row[0]): str(row[1]) for row in cur.fetchall()}
    rows: list[dict[str, Any]] = []
    for name, as_of in latest.items():
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT metrics FROM factor_lifecycle_log
                WHERE factor_name = %s AND as_of = %s
                  AND metrics ? 'recent'
                ORDER BY id DESC LIMIT 1
                """,
                (name, as_of),
            )
            record = cur.fetchone()
        recent = list((record[0] or {}).get("recent") or []) if record else []
        last = recent[-1] if recent else {}
        rows.append(
            {
                "factor_name": name,
                "as_of": as_of.isoformat() if hasattr(as_of, "isoformat") else as_of,
                "month": last.get("month"),
                "rank_ic": last.get("rank_ic"),
                "ir": last.get("ir"),
                **factor_origin_payload(sources.get(name)),
            }
        )
    rows.sort(key=lambda item: (item["rank_ic"] is None, -(item["rank_ic"] or 0.0)))
    return rows[:FACTOR_LIMIT]


def data_snapshot(conn: Connection, trade_date: date) -> date | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT data_snapshot_date FROM pipeline_run
            WHERE trade_date <= %s AND data_snapshot_date IS NOT NULL
            ORDER BY trade_date DESC LIMIT 1
            """,
            (trade_date,),
        )
        row = cur.fetchone()
    if row:
        return row[0]
    # 日终流水线尚无记录时，退回策略保存时写入的数据快照日
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT max((lineage->>'data_snapshot_date')::date)
            FROM strategy_config
            WHERE lineage->>'data_snapshot_date' IS NOT NULL
              AND (lineage->>'data_snapshot_date')::date <= %s
            """,
            (trade_date,),
        )
        row = cur.fetchone()
    return row[0] if row else None
