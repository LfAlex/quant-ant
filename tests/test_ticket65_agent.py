"""票 65 回归：只读工具、白名单、预算、会话留痕、API、关闭态零网络。

沿用票 59 验收 9：打真实 PG（独立 schema）；模型响应是**录制形状的完整 chat.completion
JSON 报文**，经 `ChatClient.transport` 注入，走真实解析与循环路径，不用 MagicMock 伪造形状。
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.agent.loop import Agent, AgentClosed, AgentDisabled, AgentSettings
from quant.agent.session import PgAgentSessionStore
from quant.agent.tools import TOOLS, ToolContext, run_tool
from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.core.config import get_settings
from quant.data.news.base import SHANGHAI
from quant.data.news.store import load_news
from quant.factor.storage import store_factor_values
from quant.llm.client import ChatClient
from quant.llm.store import save_analysis

SCHEMA = "ticket65_test"
TABLES = (
    "stock",
    "trade_calendar",
    "stock_status",
    "strategy_config",
    "strategy_signal",
    "news_item",
    "llm_analysis",
    "llm_claim_check",
    "llm_outcome_check",
    "agent_session",
    "agent_turn",
)
T = date(2026, 11, 11)
GOOD = "600000.SH"
BREAK = "600519.SH"
MODEL = "deepseek-chat"


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - 没有 PG 不算通过也不算失败
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑 scripts/bootstrap_db.sql")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture(autouse=True)
def clean(request: pytest.FixtureRequest) -> Iterator[None]:
    if "pg" not in request.fixturenames:
        yield
        return
    conn: psycopg.Connection = request.getfixturevalue("pg")
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    yield


def _connect() -> psycopg.Connection:
    return psycopg.connect(get_settings().database_url, options=f"-c search_path={SCHEMA}")


@contextlib.contextmanager
def _conn_cm() -> Iterator[psycopg.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _seed(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO strategy_signal
              (strategy_id, trade_date, symbol, score, weight, reason_codes, entry_price)
            VALUES
              (1, %s, %s, 0.91, 0.10, %s, 10.5),
              (1, %s, %s, 0.72, 0.05, %s, 20.5)
            """,
            (T, GOOD, Jsonb(["limit_up"]), T, BREAK, Jsonb(["lhb"])),
        )
        now = datetime.now(SHANGHAI)
        cur.execute(
            """
            INSERT INTO news_item
              (symbol, kind, provider, source, title, published_at, dedupe_hash)
            VALUES
              (%s, 'news', 'searxng', '测试媒体', '公司公告：签订大单', %s, 'hash-1'),
              (%s, 'news', 'searxng', '测试媒体', '行业新闻：政策利好', %s, 'hash-2')
            """,
            (GOOD, now - timedelta(hours=2), None, now - timedelta(hours=3)),
        )
    conn.commit()


def _tool_call_body(
    name: str,
    args: dict[str, Any],
    *,
    call_id: str = "call_1",
    completion_tokens: int = 48,
) -> str:
    body = {
        "id": f"chatcmpl-{call_id}",
        "object": "chat.completion",
        "created": 1762862400,
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(args, ensure_ascii=False),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {
            "prompt_tokens": 320,
            "completion_tokens": completion_tokens,
            "total_tokens": 320 + completion_tokens,
        },
    }
    return json.dumps(body, ensure_ascii=False)


def _final_body(text: str, *, completion_tokens: int = 60) -> str:
    body = {
        "id": "chatcmpl-final",
        "object": "chat.completion",
        "created": 1762862401,
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 420,
            "completion_tokens": completion_tokens,
            "total_tokens": 420 + completion_tokens,
        },
    }
    return json.dumps(body, ensure_ascii=False)


def _transport(responses: list[str], *, repeat_last: bool = False) -> Callable[[dict], str]:
    calls: list[dict] = []

    def send(body: dict[str, Any]) -> str:
        calls.append(body)
        index = min(len(calls) - 1, len(responses) - 1)
        return responses[index]

    send.calls = calls  # type: ignore[attr-defined]
    return send


def _agent(
    tmp_path: Path,
    transport: Callable[[dict], str],
    *,
    settings: AgentSettings | None = None,
) -> Agent:
    return Agent(
        data_dir=tmp_path,
        settings=settings or AgentSettings(enabled=True, max_tool_calls=6),
        client=ChatClient(api_key="test-key", model=MODEL, transport=transport),
        conn_factory=_conn_cm,
    )


def _app(tmp_path: Path, agent: Agent) -> TestClient:
    repo = PgRepository(tmp_path, connect_fn=_connect)
    return TestClient(create_app(repo, static_dir=Path("/nonexistent-dist"), agent=agent))


# ---------------------------------------------------------------- 关闭态


def test_disabled_returns_503_without_network(pg, tmp_path) -> None:
    transport = _transport([_final_body("不应该被调用")])
    agent = Agent(
        data_dir=tmp_path,
        settings=AgentSettings(enabled=False),
        client=ChatClient(api_key="test-key", model=MODEL, transport=transport),
        conn_factory=_conn_cm,
    )
    client = _app(tmp_path, agent)

    assert client.get("/api/agent/sessions").status_code == 503
    response = client.post("/api/agent/chat", json={"message": "昨天选了什么"})
    assert response.status_code == 503
    assert response.json()["detail"] == "agent_disabled"
    assert transport.calls == []
    with pytest.raises(AgentDisabled):
        agent.chat("直接调用也应被拒绝")


# ---------------------------------------------------------------- 白名单与预算


def test_whitelist_rejects_unknown_tool_and_records(pg, tmp_path) -> None:
    transport = _transport(
        [
            _tool_call_body("drop_everything", {"table": "strategy_signal"}),
            _final_body("没有可用工具，无法执行该请求。"),
        ]
    )
    agent = _agent(tmp_path, transport)

    result = agent.chat("把榜单表清空")

    assert result["status"] == "ok"
    assert "drop_everything" not in TOOLS
    turns = agent.session(result["session_id"])["turns"]
    tool_turns = [item for item in turns if item["role"] == "tool"]
    assert len(tool_turns) == 1
    assert tool_turns[0]["tool_name"] == "drop_everything"
    assert tool_turns[0]["tool_result"]["error"] == "tool_not_allowed"
    assert result["citations"] == []


def test_budget_stops_tool_loop(pg, tmp_path) -> None:
    transport = _transport([_tool_call_body("get_signals", {"date": T.isoformat()})])
    agent = _agent(tmp_path, transport, settings=AgentSettings(enabled=True, max_tool_calls=2))

    result = agent.chat("反复查榜单")

    assert result["status"] == "budget_exceeded"
    assert result["budget"]["tool_calls"] == 2
    assert result["budget"]["stopped_reason"] == "budget_exceeded"
    turns = agent.session(result["session_id"])["turns"]
    assert len([item for item in turns if item["role"] == "tool"]) == 2
    assert "预算上限" in result["reply"]
    assert len(transport.calls) == 3


def test_turn_limit_rejects_without_model_call(pg, tmp_path) -> None:
    transport = _transport([_final_body("第一轮回答。")])
    agent = _agent(tmp_path, transport, settings=AgentSettings(enabled=True, max_turns=1))

    first = agent.chat("第一问")
    assert first["status"] == "ok"
    second = agent.chat("第二问", session_id=first["session_id"])

    assert second["status"] == "turn_limit"
    assert len(transport.calls) == 1


# ---------------------------------------------------------------- 工具取数


def test_tools_match_direct_queries(pg, tmp_path) -> None:
    _seed(pg)
    ctx = ToolContext(pg, tmp_path)

    signals = run_tool("get_signals", ctx, {"date": T.isoformat()})
    with pg.cursor() as cur:
        cur.execute(
            "SELECT symbol FROM strategy_signal WHERE trade_date = %s "
            "ORDER BY score DESC NULLS LAST, symbol",
            (T,),
        )
        expected_symbols = [row[0] for row in cur.fetchall()]
    assert [item["symbol"] for item in signals.data] == expected_symbols
    assert [item["rank"] for item in signals.data] == [1, 2]
    assert signals.source_refs == [f"strategy_signal@{T.isoformat()}"]
    assert signals.truncated is False

    news = run_tool("get_news", ctx, {"symbol": GOOD, "days": 3})
    direct = load_news(pg, symbol=GOOD, since=datetime.now(SHANGHAI) - timedelta(days=3))
    assert [item["news_id"] for item in news.data] == [item["news_id"] for item in direct]
    assert news.source_refs == [f"news_item#{item['news_id']}" for item in direct]

    analysis_id = save_analysis(
        pg,
        trade_date=T,
        symbol=GOOD,
        model=MODEL,
        prompt_hash="p",
        evidence_hash="e",
        status="ok",
        payload={"conclusion": "关注", "claims": []},
        error=None,
        latency_ms=10,
        prompt_tokens=1,
        completion_tokens=1,
        code_version="test",
    )
    pg.commit()
    llm = run_tool("get_llm_analysis", ctx, {"symbol": GOOD, "date": T.isoformat()})
    assert llm.data["analysis_id"] == analysis_id
    assert llm.data["checks"] == {"claims": [], "outcomes": []}

    frame = pd.DataFrame(
        {GOOD: [0.7, 0.9], BREAK: [0.3, 0.1]},
        index=[T - timedelta(days=2), T],
    )
    assert store_factor_values(tmp_path, "rps_120", frame) == 4
    factor = run_tool(
        "get_factor", ctx, {"symbol": GOOD, "factor_id": "rps_120", "date": T.isoformat()}
    )
    assert factor.data["value"] == pytest.approx(0.9)
    assert factor.data["percentile"] == pytest.approx(100.0)
    history = run_tool(
        "get_factor_history",
        ctx,
        {"symbol": GOOD, "factor_id": "rps_120", "days": 2, "end": T.isoformat()},
    )
    assert [row["date"] for row in history.data] == [
        (T - timedelta(days=2)).isoformat(),
        T.isoformat(),
    ]


def test_tool_module_has_no_write_sql(pg) -> None:
    source = Path("quant/agent/tools.py").read_text(encoding="utf-8")
    hits = re.findall(r"\b(INSERT|UPDATE|DELETE|DROP|TRUNCATE|ALTER|CREATE)\b", source)
    assert hits == []


# ---------------------------------------------------------------- 会话与 API


def test_session_persists_and_closed_rejects(pg, tmp_path) -> None:
    transport = _transport(
        [
            _tool_call_body("get_news", {"symbol": GOOD, "days": 3}),
            _final_body("最近有 2 条新闻，来源 [news_item#1]。"),
        ]
    )
    agent = _agent(tmp_path, transport)
    _seed(pg)
    expected_refs = [
        f"news_item#{item['news_id']}"
        for item in load_news(pg, symbol=GOOD, since=datetime.now(SHANGHAI) - timedelta(days=3))
    ]

    result = agent.chat("最近有什么新闻")
    assert result["status"] == "ok"
    assert result["citations"] == expected_refs

    with _conn_cm() as conn:
        stored = PgAgentSessionStore(conn).get(result["session_id"])
    assert stored is not None
    assert [item.role for item in stored.turns] == ["user", "tool", "assistant"]
    assert stored.turns[1].tool_result["truncated"] is False
    assert stored.turns[2].source_refs == expected_refs

    agent.close_session(result["session_id"])
    with pytest.raises(AgentClosed):
        agent.chat("还能继续吗", session_id=result["session_id"])


def test_api_chat_sessions_and_close(pg, tmp_path) -> None:
    transport = _transport(
        [
            _tool_call_body("get_signals", {"date": T.isoformat()}),
            _final_body("策略选中 600000.SH 与 600519.SH，来源 [strategy_signal@2026-11-11]。"),
        ]
    )
    agent = _agent(tmp_path, transport)
    _seed(pg)
    client = _app(tmp_path, agent)

    response = client.post("/api/agent/chat", json={"message": "昨天策略选了什么"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["budget"]["tool_calls"] == 1
    assert "strategy_signal@2026-11-11" in payload["citations"]
    session_id = payload["session_id"]
    assert [item["role"] for item in payload["turns"]] == ["user", "tool", "assistant"]

    listing = client.get("/api/agent/sessions")
    assert listing.status_code == 200
    assert listing.json()[0]["session_id"] == session_id
    assert listing.json()[0]["turn_count"] == 1

    detail = client.get(f"/api/agent/sessions/{session_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "open"
    assert len(detail.json()["turns"]) == 3

    closed = client.delete(f"/api/agent/sessions/{session_id}")
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"

    rejected = client.post("/api/agent/chat", json={"session_id": session_id, "message": "继续"})
    assert rejected.status_code == 409
    assert client.get("/api/agent/sessions/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.delete("/api/agent/sessions/not-a-session").status_code == 404


def test_llm_error_keeps_audit_trail(pg, tmp_path) -> None:
    def broken(_: dict[str, Any]) -> str:
        raise RuntimeError("connection reset")

    agent = Agent(
        data_dir=tmp_path,
        settings=AgentSettings(enabled=True),
        client=ChatClient(api_key="test-key", model=MODEL, transport=broken),
        conn_factory=_conn_cm,
    )
    result = agent.chat("能回答吗")
    assert result["status"] == "llm_error"
    assert "模型调用失败" in result["reply"]
    turns = agent.session(result["session_id"])["turns"]
    assert turns[-1]["role"] == "assistant"
    assert "模型调用失败" in turns[-1]["content"]
