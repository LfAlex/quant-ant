"""数据质量中心（P1-5）：只读体检，SQL + 文件 stat，页面可随时刷新。

与日终门禁（pipeline/freshness.py）同口径复用日线/因子/榜单/事件检查；
这里再补 PG 侧辅助数据（涨跌停、资金流、两融、ETF、龙虎榜、板块、估值）、
资讯舆情采集质量、任务与链路状态。所有检查不得抛异常阻断整页。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, LiteralString

from psycopg.connection import Connection

from quant.core.db import require_row
from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.data.calendar import latest_trade_date
from quant.data.news.gate import GATE_FAIL, GATE_WARN, news_freshness
from quant.factor.storage import factor_path
from quant.pipeline.freshness import (
    _active_strategy_ids,
    _trading_days_between,
    check_event_source_lag,
    check_signals,
)

STATUS_ORDER = {"ok": 0, "skip": 1, "warn": 2, "fail": 3}

CATEGORY_LABELS = {
    "market": "行情数据",
    "factor": "因子",
    "signal": "策略榜单",
    "aux": "辅助数据",
    "content": "资讯舆情",
    "ops": "链路与任务",
}

# (表名, 日期列, 名称, 允许落后交易日)：两融属于 T+1 发布，允许 1 天。
AUX_DATASETS: tuple[tuple[LiteralString, LiteralString, str, int], ...] = (
    ("limit_pool", "trade_date", "涨跌停榜", 0),
    ("fund_flow", "trade_date", "资金流", 0),
    ("margin_trading_detail", "trade_date", "融资融券", 1),
    ("etf_share_daily", "trade_date", "ETF 份额", 0),
    ("top_traders", "trade_date", "龙虎榜席位", 0),
    ("board_snapshot", "snap_date", "板块快照", 0),
    ("daily_valuation", "trade_date", "每日估值", 0),
)


def collect_quality_report(
    conn: Connection,
    data_dir: Path | str,
    *,
    today: date | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """汇总全部体检项；单项失败降级为 fail 状态而不是整页报错。"""
    current = now or datetime.now().astimezone()
    reference = today or current.date()
    try:
        latest = latest_trade_date(conn, reference)
    except ValueError:
        latest = reference

    checks: list[dict[str, Any]] = []
    checks.append(
        _guard(lambda: _calendar_check(conn, latest, reference), "calendar", "交易日历", "market")
    )
    checks.append(_guard(lambda: _daily_check(data_dir, latest), "daily", "日线行情", "market"))
    checks.append(
        _guard(lambda: _factor_check(conn, data_dir, latest), "factors", "因子值", "factor")
    )
    checks.append(_guard(lambda: _signal_check(conn, latest), "signals", "策略榜单", "signal"))
    checks.extend(_aux_checks(conn, latest))
    checks.append(_guard(lambda: _news_check(conn, latest), "news", "新闻公告", "content"))
    checks.append(
        _guard(lambda: _social_check(conn, latest, current), "social", "社区舆情", "content")
    )
    checks.append(_guard(lambda: _task_check(conn, current), "tasks", "任务执行", "ops"))
    checks.append(_guard(lambda: _pipeline_check(conn, latest), "pipeline", "日终链路", "ops"))
    checks.append(_guard(lambda: _event_check(conn, latest), "events", "分红送转台账", "aux"))

    counts = {status: 0 for status in STATUS_ORDER}
    for check in checks:
        counts[check["status"]] = counts.get(check["status"], 0) + 1
    overall = "ok"
    if counts["fail"]:
        overall = "fail"
    elif counts["warn"]:
        overall = "warn"
    return jsonable(
        {
            "trade_date": latest,
            "generated_at": current,
            "summary": {
                "status": overall,
                "ok": counts["ok"],
                "warn": counts["warn"],
                "fail": counts["fail"],
                "skip": counts["skip"],
            },
            "categories": CATEGORY_LABELS,
            "checks": checks,
        }
    )


def _guard(collector, key: str, name: str, category: str) -> dict[str, Any]:
    try:
        return collector()
    except Exception as exc:  # noqa: BLE001 - 单项体检失败不能拖垮整页
        logger.warning("数据质量检查 {} 失败：{}", key, exc)
        return _check(
            key,
            name,
            category,
            "warn",
            f"检查执行失败：{type(exc).__name__}: {exc}",
        )


def _check(
    key: str,
    name: str,
    category: str,
    status: str,
    detail: str,
    *,
    latest: str | None = None,
    expected: str | None = None,
    metric: float | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "name": name,
        "category": category,
        "status": status,
        "detail": detail,
        "latest": latest,
        "expected": expected,
        "metric": metric,
    }


def _table_exists(conn: Connection, name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", (name,))
        return require_row(cur.fetchone())[0] is not None


def _calendar_check(conn: Connection, latest: date, reference: date) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT max(cal_date) FROM trade_calendar WHERE is_open")
        row = cur.fetchone()
    top = row[0] if row else None
    if top is None:
        return _check("calendar", "交易日历", "market", "fail", "trade_calendar 没有开市日记录")
    horizon = (top - reference).days
    if horizon < 0:
        status, note = "fail", "日历已过期，需要补录未来交易日"
    elif horizon < 7:
        status, note = "warn", f"仅覆盖到 {top}，建议补充未来交易日"
    else:
        status, note = "ok", f"已覆盖到 {top}"
    return _check(
        "calendar",
        "交易日历",
        "market",
        status,
        note,
        latest=top.isoformat(),
        expected=reference.isoformat(),
    )


def _daily_check(data_dir: Path | str, latest: date) -> dict[str, Any]:
    root = Path(data_dir) / "daily" / f"year={latest.year}"
    files = list(root.glob("symbol=*.parquet"))
    if not files:
        return _check(
            "daily",
            "日线行情",
            "market",
            "fail",
            f"没有日线分区 {root}",
            expected=latest.isoformat(),
        )
    newest = max(path.stat().st_mtime for path in files)
    written = datetime.fromtimestamp(newest)
    lag = (latest - written.date()).days
    if lag <= 0:
        status = "ok"
    elif lag <= 3:
        status = "warn"
    else:
        status = "fail"
    return _check(
        "daily",
        "日线行情",
        "market",
        status,
        f"{len(files)} 个标的文件，最近写入 {written:%m-%d %H:%M}",
        latest=written.date().isoformat(),
        expected=latest.isoformat(),
        metric=float(len(files)),
    )


def _factor_check(conn: Connection, data_dir: Path | str, latest: date) -> dict[str, Any]:
    from quant.pipeline.freshness import factor_history

    with conn.cursor() as cur:
        cur.execute("SELECT name FROM factor_registry WHERE status = 'active' ORDER BY name")
        names = [str(row[0]) for row in cur.fetchall()]
    if not names:
        return _check("factors", "因子值", "factor", "skip", "无 active 因子")
    missing = [name for name in names if not factor_path(Path(data_dir), name, latest).is_file()]
    coverage = (len(names) - len(missing)) / len(names)
    histories = factor_history(data_dir, names)
    thinnest = ""
    if histories:
        days, name = min((days, name) for name, (_, _, days) in histories.items())
        thinnest = f"；历史最薄 {name} {days} 天"
    if not missing:
        status, detail = "ok", f"{len(names)} 个 active 因子当日齐备{thinnest}"
    elif len(missing) <= 2 or coverage >= 0.9:
        status = "warn"
        detail = f"当日缺 {len(missing)}/{len(names)}：{', '.join(missing[:8])}{thinnest}"
    else:
        status = "fail"
        detail = f"当日缺 {len(missing)}/{len(names)}：{', '.join(missing[:8])}{thinnest}"
    return _check(
        "factors",
        "因子值",
        "factor",
        status,
        detail,
        expected=latest.isoformat(),
        metric=coverage,
    )


def _signal_check(conn: Connection, latest: date) -> dict[str, Any]:
    ids = _active_strategy_ids(conn)
    if not ids:
        return _check("signals", "策略榜单", "signal", "skip", "无 active 策略")
    result = check_signals(conn, latest, ids)
    return _check(
        "signals",
        "策略榜单",
        "signal",
        "ok" if result.ok else "fail",
        result.detail,
        expected=latest.isoformat(),
        metric=result.coverage,
    )


def _aux_checks(conn: Connection, latest: date) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for table, column, label, allowed in AUX_DATASETS:
        key = f"aux_{table}"
        if not _table_exists(conn, table):
            checks.append(_check(key, label, "aux", "skip", f"{table} 表不存在，先跑迁移"))
            continue
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT max({column}), count(*) FILTER "
                f"(WHERE {column} = (SELECT max({column}) FROM {table})) FROM {table}"
            )
            row = cur.fetchone()
        day, rows = row if row else (None, 0)
        if day is None:
            checks.append(_check(key, label, "aux", "fail", f"{table} 没有任何数据"))
            continue
        lag = _trading_days_between(conn, day, latest)
        if lag is None:
            status = "warn"
            note = f"最新 {day}，交易日历未覆盖无法判定落后"
        elif lag <= allowed:
            status = "ok"
            note = f"最新 {day}，{int(rows or 0)} 行"
        elif lag <= allowed + 2:
            status = "warn"
            note = f"最新 {day}，落后 {lag} 个交易日（允许 {allowed}）"
        else:
            status = "fail"
            note = f"最新 {day}，落后 {lag} 个交易日（允许 {allowed}）"
        checks.append(
            _check(
                key,
                label,
                "aux",
                status,
                note,
                latest=day.isoformat(),
                expected=latest.isoformat(),
                metric=float(rows or 0),
            )
        )
    return checks


def _news_check(conn: Connection, latest: date) -> dict[str, Any]:
    if not (_table_exists(conn, "news_item") and _table_exists(conn, "news_fetch_attempt")):
        return _check("news", "新闻公告", "content", "skip", "新闻表不存在，先跑迁移")
    gate = news_freshness(conn, latest)
    status = {"pass": "ok", GATE_WARN: "warn", GATE_FAIL: "fail"}.get(gate.status, "warn")
    fetched = gate.latest_fetched_at.isoformat() if gate.latest_fetched_at else None
    return _check(
        "news",
        "新闻公告",
        "content",
        status,
        f"[{gate.status}] {gate.detail}",
        latest=fetched,
        expected=latest.isoformat(),
    )


def _social_check(conn: Connection, latest: date, current: datetime) -> dict[str, Any]:
    if not (_table_exists(conn, "social_post") and _table_exists(conn, "social_fetch_attempt")):
        return _check("social", "社区舆情", "content", "skip", "舆情表不存在，先跑迁移")
    with conn.cursor() as cur:
        cur.execute("SELECT max(crawled_at) FROM social_post")
        crawled = require_row(cur.fetchone())[0]
        cur.execute(
            "SELECT count(*) FILTER (WHERE status = 'failed'), count(*) "
            "FROM social_fetch_attempt WHERE attempted_at >= %s",
            (current - timedelta(hours=24),),
        )
        failed, total = require_row(cur.fetchone())
    failed, total = int(failed or 0), int(total or 0)
    if crawled is None:
        return _check("social", "社区舆情", "content", "fail", "social_post 没有任何抓取记录")
    age_hours = (current - crawled).total_seconds() / 3600
    if age_hours > 72:
        status = "fail"
    elif age_hours > 26:
        status = "warn"
    else:
        status = "ok"
    ratio = failed / total if total else 0.0
    if total and ratio > 0.5:
        status = "fail"
    elif total and ratio > 0.2 and status == "ok":
        status = "warn"
    detail = f"最近抓取 {age_hours:.0f} 小时前"
    if total:
        detail += f"；近 24h 抓取失败 {failed}/{total}（{ratio:.0%}）"
    else:
        detail += "；近 24h 无抓取尝试"
    return _check(
        "social",
        "社区舆情",
        "content",
        status,
        detail,
        latest=crawled.isoformat(),
        expected=latest.isoformat(),
        metric=round(ratio, 4),
    )


def _task_check(conn: Connection, current: datetime) -> dict[str, Any]:
    if not _table_exists(conn, "task_run"):
        return _check("tasks", "任务执行", "ops", "skip", "task_run 表不存在")
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name FROM task_run WHERE status = 'failed' AND created_at >= %s "
            "ORDER BY task_id DESC LIMIT 3",
            (current - timedelta(hours=24),),
        )
        failed_names = [str(row[0]) for row in cur.fetchall()]
        cur.execute(
            "SELECT count(*) FROM task_run WHERE status = 'failed' AND created_at >= %s",
            (current - timedelta(hours=24),),
        )
        failed = int(require_row(cur.fetchone())[0] or 0)
        cur.execute(
            "SELECT count(*) FROM task_run WHERE status = 'running' AND started_at < %s",
            (current - timedelta(hours=2),),
        )
        stuck = int(require_row(cur.fetchone())[0] or 0)
    if failed >= 3:
        status = "fail"
    elif failed or stuck:
        status = "warn"
    else:
        status = "ok"
    detail = f"近 24h 失败 {failed} 个" + (f"（{', '.join(failed_names)}）" if failed_names else "")
    detail += f"；running 超过 2h {stuck} 个"
    return _check("tasks", "任务执行", "ops", status, detail, metric=float(failed))


def _pipeline_check(conn: Connection, latest: date) -> dict[str, Any]:
    if not _table_exists(conn, "pipeline_run"):
        return _check("pipeline", "日终链路", "ops", "skip", "pipeline_run 表不存在")
    with conn.cursor() as cur:
        cur.execute(
            "SELECT run_id, trade_date, status FROM pipeline_run "
            "ORDER BY started_at DESC NULLS LAST, run_id DESC LIMIT 1"
        )
        row = cur.fetchone()
        cur.execute(
            "SELECT max(trade_date) FROM pipeline_run "
            "WHERE status IN ('done', 'degraded', 'running')"
        )
        data_day = require_row(cur.fetchone())[0]
    if row is None:
        return _check("pipeline", "日终链路", "ops", "warn", "尚无链路运行记录")
    _run_id, trade_day, status = row
    lag = _trading_days_between(conn, data_day, latest) if data_day else None
    if status == "failed":
        level = "fail"
    elif status in ("degraded", "running") or (lag is not None and lag > 0):
        level = "warn"
    else:
        level = "ok"
    detail = f"最近一次 {trade_day} {status}"
    if lag is not None and lag > 0:
        detail += f"；数据落后 {lag} 个交易日"
    return _check(
        "pipeline",
        "日终链路",
        "ops",
        level,
        detail,
        latest=trade_day.isoformat() if trade_day else None,
        expected=latest.isoformat(),
    )


def _event_check(conn: Connection, latest: date) -> dict[str, Any]:
    if not _table_exists(conn, "corporate_event_source"):
        return _check("events", "分红送转台账", "aux", "skip", "事件台账表不存在")
    result = check_event_source_lag(conn, latest)
    return _check(
        "events",
        "分红送转台账",
        "aux",
        "ok" if result.ok else "warn",
        result.detail,
        latest=result.latest,
        expected=latest.isoformat(),
    )


def worst_status(checks: Iterable[dict[str, Any]]) -> str:
    worst = "ok"
    for check in checks:
        if STATUS_ORDER.get(str(check.get("status")), 0) > STATUS_ORDER[worst]:
            worst = str(check.get("status"))
    return worst
