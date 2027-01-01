"""Agent 会话与轮次存储（票 65）。

- `agent_session` / `agent_turn` 只追加，不物理删除；关闭只改 status；
- 每轮工具调用、拒绝、耗时与来源都留痕，便于复盘；
- 会话最多 `max_turns` 轮用户消息（默认 20），由循环层检查。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID, uuid4

from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.core.db import require_row
from quant.core.jsonutil import jsonable

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"


@dataclass
class AgentTurn:
    role: str
    content: str | None = None
    tool_name: str | None = None
    tool_args: dict[str, Any] | None = None
    tool_result: dict[str, Any] | None = None
    source_refs: list[str] = field(default_factory=list)
    latency_ms: int | None = None
    tokens: int | None = None
    turn_id: int | None = None
    created_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "role": self.role,
            "content": self.content,
            "tool_name": self.tool_name,
            "tool_args": self.tool_args,
            "tool_result": self.tool_result,
            "source_refs": list(self.source_refs),
            "latency_ms": self.latency_ms,
            "tokens": self.tokens,
            "created_at": self.created_at,
        }


@dataclass
class AgentSession:
    session_id: str
    model: str
    status: str = "open"
    title: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    turns: list[AgentTurn] = field(default_factory=list)

    def to_dict(self, *, with_turns: bool = False) -> dict[str, Any]:
        payload = {
            "session_id": self.session_id,
            "model": self.model,
            "status": self.status,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "turn_count": len(self.turns),
        }
        if with_turns:
            payload["turns"] = [item.to_dict() for item in self.turns]
        return payload


class AgentSessionStore(Protocol):
    def create(self, *, model: str, title: str | None = None) -> AgentSession: ...

    def list(self, limit: int = 20) -> list[AgentSession]: ...

    def get(self, session_id: str) -> AgentSession | None: ...

    def append(self, session_id: str, turn: AgentTurn) -> int: ...

    def close(self, session_id: str) -> bool: ...


class PgAgentSessionStore:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def create(self, *, model: str, title: str | None = None) -> AgentSession:
        session = AgentSession(session_id=str(uuid4()), model=model, title=title)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO agent_session (session_id, title, model, status)
                VALUES (%s, %s, %s, 'open')
                RETURNING created_at, updated_at
                """,
                (session.session_id, session.title, session.model),
            )
            row = require_row(cur.fetchone())
        session.created_at = _iso(row[0])
        session.updated_at = _iso(row[1])
        return session

    def list(self, limit: int = 20) -> list[AgentSession]:
        capped = max(1, min(int(limit), 100))
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.session_id, s.model, s.status, s.title,
                       s.created_at, s.updated_at,
                       coalesce(t.turns, 0)
                FROM agent_session s
                LEFT JOIN (
                  SELECT session_id, count(*) AS turns
                  FROM agent_turn WHERE role = 'user'
                  GROUP BY session_id
                ) t ON t.session_id = s.session_id
                ORDER BY s.updated_at DESC
                LIMIT %s
                """,
                (capped,),
            )
            rows = cur.fetchall()
        return [
            AgentSession(
                session_id=str(row[0]),
                model=str(row[1]),
                status=str(row[2]),
                title=row[3],
                created_at=_iso(row[4]),
                updated_at=_iso(row[5]),
                turns=[AgentTurn(role=ROLE_USER) for _ in range(int(row[6]))],
            )
            for row in rows
        ]

    def get(self, session_id: str) -> AgentSession | None:
        if not _valid_uuid(session_id):
            return None
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT session_id, model, status, title, created_at, updated_at
                FROM agent_session WHERE session_id = %s
                """,
                (session_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            cur.execute(
                """
                SELECT turn_id, role, content, tool_name, tool_args, tool_result,
                       source_refs, latency_ms, tokens, created_at
                FROM agent_turn WHERE session_id = %s ORDER BY turn_id
                """,
                (session_id,),
            )
            turns = cur.fetchall()
        return AgentSession(
            session_id=str(row[0]),
            model=str(row[1]),
            status=str(row[2]),
            title=row[3],
            created_at=_iso(row[4]),
            updated_at=_iso(row[5]),
            turns=[_turn_row(item) for item in turns],
        )

    def append(self, session_id: str, turn: AgentTurn) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO agent_turn (
                  session_id, role, content, tool_name, tool_args,
                  tool_result, source_refs, latency_ms, tokens
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING turn_id, created_at
                """,
                (
                    session_id,
                    turn.role,
                    turn.content,
                    turn.tool_name,
                    Jsonb(jsonable(turn.tool_args)) if turn.tool_args is not None else None,
                    Jsonb(jsonable(turn.tool_result)) if turn.tool_result is not None else None,
                    Jsonb(list(turn.source_refs)),
                    turn.latency_ms,
                    turn.tokens,
                ),
            )
            row = require_row(cur.fetchone())
            cur.execute(
                "UPDATE agent_session SET updated_at = now() WHERE session_id = %s",
                (session_id,),
            )
        turn.turn_id = int(row[0])
        turn.created_at = _iso(row[1])
        return turn.turn_id

    def close(self, session_id: str) -> bool:
        if not _valid_uuid(session_id):
            return False
        with self.conn.cursor() as cur:
            cur.execute(
                """
                UPDATE agent_session SET status = 'closed', updated_at = now()
                WHERE session_id = %s AND status = 'open'
                """,
                (session_id,),
            )
            return bool(cur.rowcount)


def _turn_row(row: Sequence[Any]) -> AgentTurn:
    return AgentTurn(
        turn_id=int(row[0]),
        role=str(row[1]),
        content=row[2],
        tool_name=row[3],
        tool_args=row[4],
        tool_result=row[5],
        source_refs=list(row[6] or []),
        latency_ms=row[7],
        tokens=row[8],
        created_at=_iso(row[9]),
    )


def _valid_uuid(value: str) -> bool:
    try:
        UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
