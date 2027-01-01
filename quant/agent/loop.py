"""Agent 工具调用循环（票 65）。

- 模型 → 解析 tool_calls → 白名单执行 → 回填 → 直到无 tool call 或触预算；
- 预算：工具调用次数、总输出 token、整体耗时；超限即停并返回已得结论；
- 只读：工具层无写 SQL；本模块只写 agent_session / agent_turn 留痕；
- 默认关闭：`QUANT_AGENT_ENABLED=1` 且有密钥才发网络请求。
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from psycopg.connection import Connection

from quant.agent.prompt import SYSTEM_PROMPT
from quant.agent.session import (
    ROLE_ASSISTANT,
    ROLE_TOOL,
    ROLE_USER,
    AgentSession,
    AgentSessionStore,
    AgentTurn,
    PgAgentSessionStore,
)
from quant.agent.tools import TOOLS, ToolContext, openai_tools, run_tool
from quant.core.db import get_conn
from quant.core.jsonutil import jsonable
from quant.llm.client import ChatClient, ChatResult
from quant.llm.routing import RoutedChat, providers

STATUS_OK = "ok"
STATUS_BUDGET = "budget_exceeded"
STATUS_TURN_LIMIT = "turn_limit"
STATUS_TIMEOUT = "timeout"
STATUS_LLM_ERROR = "llm_error"

DEFAULT_PER_CALL_TOKENS = 800
MIN_CALL_TOKENS = 64


class AgentDisabled(RuntimeError):
    """未启用或无密钥；API 映射 503 agent_disabled。"""


class AgentNotFound(RuntimeError):
    """会话不存在。"""


class AgentClosed(RuntimeError):
    """会话已关闭，拒绝新消息。"""


@dataclass(frozen=True)
class AgentSettings:
    enabled: bool | None = None
    model: str | None = None
    max_tool_calls: int = 6
    timeout: float = 20.0
    max_tokens: int = 2000
    temperature: float = 0.2
    max_turns: int = 20
    per_call_tokens: int = DEFAULT_PER_CALL_TOKENS

    def resolved_enabled(self) -> bool:
        return _env_flag("QUANT_AGENT_ENABLED") if self.enabled is None else self.enabled

    def resolved_model(self) -> str:
        return (
            self.model
            or os.getenv("QUANT_AGENT_MODEL")
            or os.getenv("QUANT_DEEPSEEK_MODEL")
            or "deepseek-chat"
        )

    def resolved_max_tool_calls(self) -> int:
        return max(1, int(os.getenv("QUANT_AGENT_MAX_TOOL_CALLS", str(self.max_tool_calls))))

    def resolved_timeout(self) -> float:
        return float(os.getenv("QUANT_AGENT_TIMEOUT", str(self.timeout)))

    def resolved_max_tokens(self) -> int:
        return max(MIN_CALL_TOKENS, int(os.getenv("QUANT_AGENT_MAX_TOKENS", str(self.max_tokens))))


ConnFactory = Callable[[], Any]


class Agent:
    """按需取数的只读问股助手；一次 `chat` 最多 N 次工具调用。"""

    def __init__(
        self,
        *,
        data_dir: Path | str,
        settings: AgentSettings | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        client: ChatClient | None = None,
        conn_factory: ConnFactory | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.settings = settings or AgentSettings()
        self.api_key = (
            api_key or os.getenv("DEEPSEEK_API_KEY") or os.getenv("QUANT_DEEPSEEK_API_KEY")
        )
        self.base_url = (
            base_url or os.getenv("QUANT_DEEPSEEK_BASE_URL") or "https://api.deepseek.com"
        ).rstrip("/")
        self.model = self.settings.resolved_model()
        self._client = client
        self._conn_factory: ConnFactory = conn_factory or get_conn

    @property
    def enabled(self) -> bool:
        return self.settings.resolved_enabled()

    @property
    def available(self) -> bool:
        return self.enabled and (self._client is not None or bool(self.api_key or providers()))

    def chat(self, message: str, *, session_id: str | None = None) -> dict[str, Any]:
        text = (message or "").strip()
        if not text:
            raise ValueError("message 不能为空")
        if not self.available:
            raise AgentDisabled("agent_disabled")
        with self._conn_factory() as conn:
            store = PgAgentSessionStore(conn)
            session = self._open_session(store, session_id, text)
            user_turns = sum(1 for item in session.turns if item.role == ROLE_USER)
            if user_turns >= self.settings.max_turns:
                return self._reply(
                    session,
                    reply=f"本会话已达 {self.settings.max_turns} 轮上限，请新建会话继续。",
                    citations=[],
                    status=STATUS_TURN_LIMIT,
                    budget=self._budget(0, 0, 0.0, STATUS_TURN_LIMIT),
                )
            store.append(session.session_id, AgentTurn(role=ROLE_USER, content=text))
            result = self._loop(conn, store, session, text)
            final = store.get(session.session_id) or session
        return self._reply(
            final,
            reply=result["reply"],
            citations=result["citations"],
            status=result["status"],
            budget=result["budget"],
        )

    def list_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        self._require_available()
        with self._conn_factory() as conn:
            rows = PgAgentSessionStore(conn).list(limit)
        return [item.to_dict() for item in rows]

    def session(self, session_id: str) -> dict[str, Any]:
        self._require_available()
        with self._conn_factory() as conn:
            row = PgAgentSessionStore(conn).get(session_id)
        if row is None:
            raise AgentNotFound(session_id)
        return row.to_dict(with_turns=True)

    def close_session(self, session_id: str) -> dict[str, Any]:
        self._require_available()
        with self._conn_factory() as conn:
            store = PgAgentSessionStore(conn)
            if store.get(session_id) is None:
                raise AgentNotFound(session_id)
            store.close(session_id)
        return {"session_id": session_id, "status": "closed"}

    # ---- 内部 ----

    def _require_available(self) -> None:
        if not self.available:
            raise AgentDisabled("agent_disabled")

    def _open_session(
        self,
        store: AgentSessionStore,
        session_id: str | None,
        message: str,
    ) -> AgentSession:
        if session_id:
            session = store.get(session_id)
            if session is None:
                raise AgentNotFound(session_id)
            if session.status != "open":
                raise AgentClosed(session_id)
            return session
        return store.create(model=self.model, title=message[:60])

    def _loop(
        self,
        conn: Connection,
        store: AgentSessionStore,
        session: AgentSession,
        message: str,
    ) -> dict[str, Any]:
        settings = self.settings
        max_tool_calls = settings.resolved_max_tool_calls()
        timeout = settings.resolved_timeout()
        token_budget = settings.resolved_max_tokens()
        started = time.monotonic()
        messages = self._messages(session.turns)
        messages.append({"role": "user", "content": message})
        citations: list[str] = []
        tool_calls_used = 0
        tokens_used = 0
        stopped: str | None = None

        while True:
            elapsed = time.monotonic() - started
            if elapsed >= timeout:
                stopped = STATUS_TIMEOUT
                break
            remaining = token_budget - tokens_used
            if remaining < MIN_CALL_TOKENS:
                stopped = STATUS_BUDGET
                break
            try:
                result = self._complete(
                    messages,
                    max_tokens=min(settings.per_call_tokens, remaining),
                    timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001 - 外部失败给出可读结论
                store.append(
                    session.session_id,
                    AgentTurn(
                        role=ROLE_ASSISTANT,
                        content=f"模型调用失败：{type(exc).__name__}: {exc}",
                    ),
                )
                return {
                    "reply": f"模型调用失败，未产生新结论：{exc}",
                    "citations": citations,
                    "status": STATUS_LLM_ERROR,
                    "budget": self._budget(tool_calls_used, tokens_used, elapsed, STATUS_LLM_ERROR),
                }
            tokens_used += result.completion_tokens or 0

            if not result.tool_calls:
                reply = result.text.strip() or "模型没有返回内容。"
                store.append(
                    session.session_id,
                    AgentTurn(
                        role=ROLE_ASSISTANT,
                        content=reply,
                        source_refs=list(dict.fromkeys(citations)),
                        latency_ms=result.latency_ms,
                        tokens=result.completion_tokens,
                    ),
                )
                return {
                    "reply": reply,
                    "citations": list(dict.fromkeys(citations)),
                    "status": STATUS_OK,
                    "budget": self._budget(tool_calls_used, tokens_used, elapsed, None),
                }

            messages.append(
                {
                    "role": "assistant",
                    "content": result.text or "",
                    "tool_calls": [item.to_dict() for item in result.tool_calls],
                }
            )
            for call in result.tool_calls:
                if tool_calls_used >= max_tool_calls:
                    stopped = STATUS_BUDGET
                    break
                tool_calls_used += 1
                args = call.parsed_arguments()
                if call.name not in TOOLS:
                    payload = {"error": "tool_not_allowed", "tool": call.name}
                    store.append(
                        session.session_id,
                        AgentTurn(
                            role=ROLE_TOOL,
                            tool_name=call.name,
                            tool_args=args,
                            tool_result=payload,
                        ),
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": json.dumps(payload, ensure_ascii=False),
                        }
                    )
                    continue
                tool_result = run_tool(call.name, ToolContext(conn, self.data_dir), args)
                payload = tool_result.to_dict()
                citations.extend(tool_result.source_refs)
                store.append(
                    session.session_id,
                    AgentTurn(
                        role=ROLE_TOOL,
                        tool_name=call.name,
                        tool_args=args,
                        tool_result=payload,
                        source_refs=tool_result.source_refs,
                    ),
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": json.dumps(payload, ensure_ascii=False),
                    }
                )
            if stopped == STATUS_BUDGET:
                break

        reply = (
            "已达到本次请求的预算上限（"
            + ("工具调用次数" if stopped == STATUS_BUDGET else "耗时")
            + "），先基于已取到的证据回答；如需继续请新建一轮或缩小问题。"
        )
        store.append(
            session.session_id,
            AgentTurn(
                role=ROLE_ASSISTANT, content=reply, source_refs=list(dict.fromkeys(citations))
            ),
        )
        return {
            "reply": reply,
            "citations": list(dict.fromkeys(citations)),
            "status": stopped or STATUS_BUDGET,
            "budget": self._budget(tool_calls_used, tokens_used, elapsed, stopped),
        }

    def _complete(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        timeout: float,
    ) -> ChatResult:
        if isinstance(self._client, ChatClient):
            return self._client.complete(
                messages,
                temperature=self.settings.temperature,
                max_tokens=max_tokens,
                tools=openai_tools(),
            )
        client = RoutedChat(
            api_key=self.api_key or "",
            base_url=self.base_url,
            model=self.model,
            timeout=timeout,
        )
        return client.complete(
            messages,
            temperature=self.settings.temperature,
            max_tokens=max_tokens,
            tools=openai_tools(),
        )

    @staticmethod
    def _messages(turns: list[AgentTurn]) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        for turn in turns:
            if turn.role == ROLE_USER and turn.content:
                messages.append({"role": "user", "content": turn.content})
            elif turn.role == ROLE_ASSISTANT and turn.content:
                messages.append({"role": "assistant", "content": turn.content})
        return messages

    def _budget(
        self,
        tool_calls: int,
        tokens: int,
        elapsed_s: float,
        stopped_reason: str | None,
    ) -> dict[str, Any]:
        settings = self.settings
        return {
            "tool_calls": tool_calls,
            "max_tool_calls": settings.resolved_max_tool_calls(),
            "tokens": tokens,
            "max_tokens": settings.resolved_max_tokens(),
            "elapsed_ms": int(elapsed_s * 1000),
            "timeout_ms": int(settings.resolved_timeout() * 1000),
            "stopped_reason": stopped_reason,
        }

    @staticmethod
    def _reply(
        session: AgentSession,
        *,
        reply: str,
        citations: list[str],
        status: str,
        budget: dict[str, Any],
    ) -> dict[str, Any]:
        return jsonable(
            {
                "session_id": session.session_id,
                "reply": reply,
                "citations": citations,
                "status": status,
                "budget": budget,
                "turns": [item.to_dict() for item in session.turns],
            }
        )


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")
