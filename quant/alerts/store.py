"""统一告警事件（P0-2 起）：站内列表 + 外部渠道，dedupe_key 保证同日同规则只发一次。

P1-4 提醒中心复用同一张表做规则、订阅与历史；这里只负责写入、去重与投递。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.core.db import require_row
from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.notify.base import NotifyMessage
from quant.notify.router import NotifyRouter

SEVERITIES = ("info", "warning", "critical")


@dataclass(frozen=True)
class AlertEvent:
    kind: str
    severity: str
    source: str
    title: str
    body: str = ""
    source_ref: str | None = None
    trade_date: date | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"未知告警级别 {self.severity!r}")

    def dedupe_key(self) -> str:
        parts = [self.kind, self.source, self.source_ref or "", self.title]
        return ":".join(parts)[:160]


def emit_alert(
    conn: Connection,
    event: AlertEvent,
    *,
    dedupe_key: str | None = None,
    router: NotifyRouter | None = None,
) -> int | None:
    """写入站内告警并（可选）推送到外部渠道；重复事件返回 None。"""
    key = (dedupe_key or event.dedupe_key())[:160]
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO alert_event
              (kind, severity, source, source_ref, trade_date, title, body, payload, dedupe_key)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (dedupe_key) DO NOTHING
            RETURNING alert_id
            """,
            (
                event.kind,
                event.severity,
                event.source,
                event.source_ref,
                event.trade_date,
                event.title,
                event.body,
                Jsonb(jsonable(dict(event.payload))),
                key,
            ),
        )
        row = cur.fetchone()
    if row is None:
        return None
    alert_id = int(row[0])
    if router is not None:
        _deliver(conn, alert_id, event, key, router)
    return alert_id


def _deliver(
    conn: Connection,
    alert_id: int,
    event: AlertEvent,
    key: str,
    router: NotifyRouter,
) -> None:
    try:
        report = router.send(
            NotifyMessage(
                kind="alert",
                title=event.title,
                text=event.body or event.title,
                trade_date=event.trade_date,
                dedupe_key=key,
            ),
            channels=_subscription_channels(conn, event.kind),
        )
        delivered: dict[str, Any] = report.to_dict()
    except Exception as exc:  # noqa: BLE001 - 投递失败不影响站内告警
        logger.error("告警 {} 外部投递失败：{}", alert_id, exc)
        delivered = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE alert_event SET delivered = %s WHERE alert_id = %s",
            (Jsonb(jsonable(delivered)), alert_id),
        )


def _subscription_channels(conn: Connection, kind: str) -> list[str] | None:
    """该告警类型的外部订阅；None 表示未配置，沿用默认路由。"""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('alert_subscription')")
        if require_row(cur.fetchone())[0] is None:
            return None
        cur.execute(
            "SELECT channel, enabled FROM alert_subscription WHERE kind = %s",
            (kind,),
        )
        rows = cur.fetchall()
    if not rows:
        return None
    return [str(channel) for channel, enabled in rows if enabled]
