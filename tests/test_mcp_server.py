from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from quant.agent import mcp_server as server


def test_disabled_mcp_never_starts(monkeypatch):
    monkeypatch.delenv("QUANT_MCP_ENABLED", raising=False)
    start = Mock()
    monkeypatch.setattr(server, "serve", start)
    server.main()
    start.assert_not_called()


@pytest.mark.parametrize("limit", ["calls", "timeout", "tokens"])
def test_mcp_limits_stop_and_audit(monkeypatch, limit):
    conn, audit, tool = Mock(), Mock(), Mock()
    audit.create.return_value = SimpleNamespace(session_id="session")
    monkeypatch.setattr(server, "get_conn", lambda: nullcontext(conn))
    monkeypatch.setattr(server, "PgAgentSessionStore", lambda db: audit)
    monkeypatch.setattr(server, "run_tool", tool)
    monkeypatch.setenv("QUANT_AGENT_MAX_TOOL_CALLS", "1" if limit == "calls" else "6")
    monkeypatch.setenv("QUANT_AGENT_MAX_TOKENS", "2000")
    monkeypatch.setenv("QUANT_AGENT_TIMEOUT", "20")
    tool.return_value.source_refs = []
    tool.return_value.to_dict.return_value = {"status": "ok"}
    session = server.Session()
    name = next(iter(server.TOOLS))
    assert session.call(name, {})["status"] == "ok"
    if limit == "timeout":
        session.started = server.time.monotonic() - 30
    if limit == "tokens":
        tool.return_value.to_dict.return_value = {"data": "x" * 3000}
    stopped = session.call(name, {})
    assert stopped["status"] == "budget_exceeded"
    assert stopped["previous"] == [{"tool": name, "result": {"status": "ok"}}]
    assert session.call(name, {})["status"] == "budget_exceeded"
    assert tool.call_count == (2 if limit == "tokens" else 1)
    assert audit.append.call_count == 3
    conn.execute.assert_any_call("SET TRANSACTION READ ONLY")
