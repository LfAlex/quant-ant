"""P2-8 AI 反馈与模型对比：看板聚合口径与反馈 CRUD/API。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quant.core.config import get_settings
from quant.llm.review import (
    clear_feedback,
    load_feedback,
    model_comparison,
    recent_feedback,
    save_feedback,
)

SCHEMA = "llm_review_test"
TABLES = ("llm_analysis", "llm_claim_check", "llm_outcome_check", "llm_feedback")
DAY = date(2026, 11, 27)


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture
def schema(pg: psycopg.Connection) -> Iterator[psycopg.Connection]:
    with pg.cursor() as cur:
        cur.execute(f"SET search_path TO {SCHEMA}")
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    _seed(pg)
    yield pg
    with pg.cursor() as cur:
        cur.execute("SET search_path TO public")


@pytest.fixture
def client(schema: psycopg.Connection):
    from quant.api.routers.llm_review import llm_conn, router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[llm_conn] = lambda: schema
    return TestClient(app)


def _analysis(
    conn: psycopg.Connection,
    symbol: str,
    model: str,
    prompt_hash: str,
    status: str,
    *,
    latency: int | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO llm_analysis
              (trade_date, symbol, model, prompt_hash, evidence_hash, status,
               conclusion, latency_ms, prompt_tokens, completion_tokens)
            VALUES (%s, %s, %s, %s, %s, %s, '{"conclusion": "关注"}', %s, %s, %s)
            RETURNING analysis_id
            """,
            (
                DAY,
                symbol,
                model,
                prompt_hash,
                f"ev-{symbol}",
                status,
                latency,
                prompt_tokens,
                completion_tokens,
            ),
        )
        return int(cur.fetchone()[0])


def _claim(conn: psycopg.Connection, analysis_id: int, verdict: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO llm_claim_check (analysis_id, claim_path, cited_key, verdict) "
            "VALUES (%s, 'trend', 'kline.close@000001.SZ#2026-11-27', %s)",
            (analysis_id, verdict),
        )


def _outcome(conn: psycopg.Connection, analysis_id: int, verdict: str, horizon: int = 5) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO llm_outcome_check (analysis_id, horizon_days, verdict) "
            "VALUES (%s, %s, %s)",
            (analysis_id, horizon, verdict),
        )


def _seed(conn: psycopg.Connection) -> None:
    a1 = _analysis(
        conn, "000001.SZ", "m1", "p1", "ok", latency=1000, prompt_tokens=100, completion_tokens=50
    )
    a2 = _analysis(
        conn, "000002.SZ", "m1", "p1", "ok", latency=3000, prompt_tokens=200, completion_tokens=100
    )
    _analysis(conn, "000003.SZ", "m1", "p1", "schema_error")
    b1 = _analysis(conn, "600000.SH", "m2", "p2", "ok", latency=800)
    _claim(conn, a1, "pass")
    _claim(conn, a1, "mismatch")
    _claim(conn, a2, "pass")
    _claim(conn, b1, "pass")
    _outcome(conn, a1, "hit")
    _outcome(conn, a1, "miss", horizon=10)
    _outcome(conn, a2, "hit")
    save_feedback(conn, a1, "useful", "论点清晰")
    save_feedback(conn, a2, "not_useful")


def test_model_comparison_aggregates(schema: psycopg.Connection) -> None:
    result = model_comparison(schema, days=30)
    models = {row["model"]: row for row in result["models"]}
    assert set(models) == {"m1", "m2"}

    m1 = models["m1"]
    assert (m1["analyses"], m1["ok"], m1["errors"]) == (3, 2, 1)
    assert m1["ok_rate"] == 0.6667
    assert (m1["claim_checks"], m1["claim_bad"]) == (3, 1)
    assert m1["claim_pass_rate"] == 0.6667
    assert (m1["outcome_settled"], m1["outcome_hits"]) == (3, 2)
    assert m1["hit_rate"] == 0.6667
    assert (m1["feedback_total"], m1["feedback_useful"]) == (2, 1)
    assert m1["useful_rate"] == 0.5
    assert m1["avg_latency_ms"] == 2000
    assert m1["tokens"] == 450

    m2 = models["m2"]
    assert m2["ok_rate"] == 1
    assert m2["claim_pass_rate"] == 1
    assert m2["hit_rate"] is None
    assert m2["useful_rate"] is None

    prompts = {(row["model"], row["prompt_hash"]): row for row in result["prompts"]}
    assert prompts[("m1", "p1")]["analyses"] == 3
    assert prompts[("m2", "p2")]["analyses"] == 1


def test_feedback_upsert_recent_and_clear(schema: psycopg.Connection) -> None:
    with schema.cursor() as cur:
        cur.execute("SELECT analysis_id FROM llm_analysis WHERE symbol = '000001.SZ'")
        analysis_id = int(cur.fetchone()[0])

    updated = save_feedback(schema, analysis_id, "not_useful", "第二次评价")
    assert updated["verdict"] == "not_useful"
    assert updated["note"] == "第二次评价"
    assert load_feedback(schema, analysis_id)["verdict"] == "not_useful"

    items = recent_feedback(schema, limit=10)
    assert len(items) == 2
    assert items[0]["analysis_id"] == analysis_id
    assert items[0]["symbol"] == "000001.SZ"
    assert items[0]["conclusion"] == "关注"

    assert clear_feedback(schema, analysis_id)
    assert load_feedback(schema, analysis_id) is None
    assert not clear_feedback(schema, analysis_id)

    with pytest.raises(ValueError):
        save_feedback(schema, analysis_id, "maybe")


def test_feedback_api(client: TestClient, schema: psycopg.Connection) -> None:
    with schema.cursor() as cur:
        cur.execute("SELECT analysis_id FROM llm_analysis WHERE symbol = '600000.SH'")
        analysis_id = int(cur.fetchone()[0])

    created = client.post(
        f"/api/llm/analyses/{analysis_id}/feedback",
        json={"verdict": "useful", "note": "  依据充分  "},
    )
    assert created.status_code == 200
    assert created.json()["note"] == "依据充分"

    listed = client.get("/api/llm/feedback").json()
    assert listed["count"] == 3

    comparison = client.get("/api/llm/model-comparison", params={"days": 7}).json()
    assert comparison["days"] == 7
    assert {row["model"] for row in comparison["models"]} == {"m1", "m2"}

    assert (
        client.post(
            f"/api/llm/analyses/{analysis_id}/feedback", json={"verdict": "unknown"}
        ).status_code
        == 422
    )
    assert (
        client.post("/api/llm/analyses/99999/feedback", json={"verdict": "useful"}).status_code
        == 404
    )

    assert client.delete(f"/api/llm/analyses/{analysis_id}/feedback").status_code == 204
    assert client.delete(f"/api/llm/analyses/{analysis_id}/feedback").status_code == 404
