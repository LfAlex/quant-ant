"""Optional local stdio interface to the read-only agent registry."""

import asyncio
import json
import os
import time
from typing import Any

from quant.agent.loop import AgentSettings
from quant.agent.session import AgentTurn, PgAgentSessionStore
from quant.agent.tools import TOOLS, ToolContext, run_tool
from quant.core.config import get_settings
from quant.core.db import get_conn


class Session:
    def __init__(self) -> None:
        self.settings = AgentSettings()
        self.started: float | None = None
        self.session_id: str | None = None
        self.calls = 0
        self.tokens = 0
        self.results: list[dict[str, Any]] = []

    def call(self, name: str, arguments: dict) -> dict:
        start = time.monotonic()
        if self.started is None:
            self.started = start
        remaining = self.settings.resolved_timeout() - (start - self.started)
        available = self.settings.resolved_max_tokens() - self.tokens
        refs = []
        used = 0
        if name not in TOOLS:
            raise ValueError("工具未注册")
        if (
            remaining <= 0
            or self.calls >= self.settings.resolved_max_tool_calls()
            or available <= 0
        ):
            result = {"status": "budget_exceeded", "previous": self.results}
        else:
            self.calls += 1
            try:
                with get_conn() as conn:
                    conn.execute("SET TRANSACTION READ ONLY")
                    timeout = min(remaining, TOOLS[name].timeout_s)
                    conn.execute(
                        "SELECT set_config('statement_timeout',%s,true)",
                        (str(max(1, int(timeout * 1000))),),
                    )
                    output = run_tool(name, ToolContext(conn, get_settings().data_dir), arguments)
                result = output.to_dict()
                used = len(json.dumps(result, ensure_ascii=False).encode())
                if used > available or time.monotonic() - start > remaining:
                    result = {
                        "status": "budget_exceeded",
                        "reason": "tokens" if used > available else "timeout",
                        "previous": self.results,
                    }
                    used = available
                else:
                    refs = output.source_refs
                    self.results.append({"tool": name, "result": result})
                self.tokens += used
            except Exception as exc:
                result = {"status": "error", "reason": type(exc).__name__}
        with get_conn() as audit:
            store = PgAgentSessionStore(audit)
            if self.session_id is None:
                self.session_id = store.create(model="mcp", title="MCP 只读查询").session_id
            store.append(
                self.session_id,
                AgentTurn(
                    role="tool",
                    tool_name=name,
                    tool_args=arguments,
                    tool_result=result,
                    source_refs=refs,
                    latency_ms=int((time.monotonic() - start) * 1000),
                    tokens=used,
                ),
            )
        return {"session_id": self.session_id, **result}


async def serve() -> None:
    from mcp import types
    from mcp.server import Server
    from mcp.server.stdio import stdio_server

    server = Server("quant-ant")
    session = Session()
    lock = asyncio.Lock()

    @server.list_tools()
    async def definitions():
        return [
            types.Tool(
                name=tool.name,
                description=tool.description,
                inputSchema=tool.parameters,
                annotations=types.ToolAnnotations(readOnlyHint=True),
            )
            for tool in TOOLS.values()
        ]

    @server.call_tool()
    async def invoke(name: str, arguments: dict):
        async with lock:
            result = await asyncio.to_thread(session.call, name, arguments)
        return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    async with stdio_server() as streams:
        await server.run(*streams, server.create_initialization_options())


def main() -> None:
    if os.getenv("QUANT_MCP_ENABLED", "").lower() in {"1", "true", "yes"}:
        asyncio.run(serve())


if __name__ == "__main__":
    main()
