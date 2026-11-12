"""通知去重与投递留痕。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Protocol

from psycopg.connection import Connection

from quant.notify.base import ChannelResult


class NotifyLog(Protocol):
    def try_claim(self, kind: str, dedupe_key: str) -> bool: ...

    def record(
        self,
        kind: str,
        dedupe_key: str,
        channels: Sequence[str],
        results: Sequence[ChannelResult],
    ) -> None: ...


class InMemoryNotifyLog:
    """进程内去重（测试与无库场景）。"""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], dict[str, Any]] = {}

    def try_claim(self, kind: str, dedupe_key: str) -> bool:
        key = (kind, dedupe_key)
        if key in self.entries:
            return False
        self.entries[key] = {"channels": [], "results": []}
        return True

    def record(
        self,
        kind: str,
        dedupe_key: str,
        channels: Sequence[str],
        results: Sequence[ChannelResult],
    ) -> None:
        self.entries[(kind, dedupe_key)] = {
            "channels": list(channels),
            "results": [item.to_dict() for item in results],
        }


class PgNotifyLog:
    """`notify_log` 表：跨进程去重 + 审计。"""

    def __init__(self, conn: Connection, *, commit: bool = True) -> None:
        self.conn = conn
        self._commit = commit

    def try_claim(self, kind: str, dedupe_key: str) -> bool:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO notify_log (kind, dedupe_key, channels, results)
                VALUES (%s, %s, '[]'::jsonb, '[]'::jsonb)
                ON CONFLICT (kind, dedupe_key) DO NOTHING
                RETURNING id
                """,
                (kind, dedupe_key),
            )
            row = cur.fetchone()
        if self._commit:
            self.conn.commit()
        return row is not None

    def record(
        self,
        kind: str,
        dedupe_key: str,
        channels: Sequence[str],
        results: Sequence[ChannelResult],
    ) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                UPDATE notify_log
                SET channels = %s, results = %s
                WHERE kind = %s AND dedupe_key = %s
                """,
                (
                    json.dumps(list(channels), ensure_ascii=False),
                    json.dumps([item.to_dict() for item in results], ensure_ascii=False),
                    kind,
                    dedupe_key,
                ),
            )
        if self._commit:
            self.conn.commit()
