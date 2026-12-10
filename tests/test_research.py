"""P2-7 研究笔记与档案：归档幂等、关联回填与只读/CRUD API。"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from datetime import date

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quant.core.config import get_settings
from quant.research.store import (
    archive_current_decision,
    archive_decision,
    create_note,
    delete_note,
    get_archive,
    get_note,
    list_archives,
    list_notes,
    update_note,
)

SCHEMA = "research_test"
TABLES = ("research_archive", "research_note", "decision_report", "stock")
DAY = date(2026, 11, 27)
AAA = "000001.SZ"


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
        cur.execute(
            "INSERT INTO stock (symbol, name, exchange, board, list_date) "
            "VALUES (%s, '平安银行', 'SZ', '主板', '2000-01-01')",
            (AAA,),
        )
    yield pg
    with pg.cursor() as cur:
        cur.execute("SET search_path TO public")


@pytest.fixture
def client(schema: psycopg.Connection):
    from quant.api.routers.research import research_conn, router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[research_conn] = lambda: schema
    return TestClient(app)


def _decision_payload(conclusions: tuple[str, str] = ("关注", "观望")) -> dict:
    return {
        "trade_date": DAY.isoformat(),
        "generated_at": f"{DAY.isoformat()}T15:30:00+08:00",
        "strategies": [{"strategy_id": 1, "name": "动量"}],
        "cards": [{"symbol": AAA, "conclusion": value} for value in conclusions],
        "data_quality": {"gates": {}, "degraded_cards": []},
    }


def _seed_decision(schema: psycopg.Connection) -> dict:
    payload = _decision_payload()
    with schema.cursor() as cur:
        cur.execute(
            "INSERT INTO decision_report (trade_date, payload, content_hash) VALUES (%s, %s, 'h1')",
            (DAY, json.dumps(payload)),
        )
    return payload


def test_archive_decision_is_idempotent(schema: psycopg.Connection) -> None:
    payload = _decision_payload()
    first, created = archive_decision(schema, payload)
    assert created
    assert first["type_label"] == "决策报告"
    assert first["trade_date"] == DAY.isoformat()
    assert "个股卡 2 张" in first["summary"]
    assert "关注 1" in first["summary"]

    second, created_again = archive_decision(schema, payload)
    assert not created_again
    assert second["archive_id"] == first["archive_id"]

    changed = _decision_payload(("回避", "回避"))
    third, created_third = archive_decision(schema, changed)
    assert created_third
    assert third["archive_id"] != first["archive_id"]


def test_archive_current_decision_and_listing(schema: psycopg.Connection) -> None:
    _seed_decision(schema)
    result = archive_current_decision(schema, DAY)
    assert result is not None
    item, created = result
    assert created

    listed = list_archives(schema, archive_type="decision", q="决策")
    assert listed["count"] == 1
    assert listed["items"][0]["archive_id"] == item["archive_id"]
    assert "payload" not in listed["items"][0]

    detail = get_archive(schema, item["archive_id"])
    assert detail is not None
    assert detail["payload"]["trade_date"] == DAY.isoformat()
    assert detail["notes"] == []

    assert archive_current_decision(schema, date(2026, 11, 1)) is None
    assert get_archive(schema, 99999) is None


def test_notes_crud_and_filters(schema: psycopg.Connection) -> None:
    note = create_note(
        schema,
        title="  龙头复盘  ",
        body="第一行结论\n第二行细节",
        tags=["复盘", "复盘", "  "],
        symbol=AAA,
    )
    assert note["title"] == "龙头复盘"
    assert note["tags"] == ["复盘"]
    assert note["stock_name"] == "平安银行"
    assert note["excerpt"] == "第一行结论"

    listed = list_notes(schema, tag="复盘", symbol=AAA)
    assert listed["count"] == 1
    assert listed["tags"] == ["复盘"]
    assert list_notes(schema, q="第二行")["count"] == 1
    assert list_notes(schema, tag="计划")["count"] == 0

    updated = update_note(
        schema, note["note_id"], {"title": "龙头复盘（修订）", "body": "", "tags": ["计划"]}
    )
    assert updated is not None
    assert updated["title"] == "龙头复盘（修订）"
    assert updated["tags"] == ["计划"]
    assert get_note(schema, note["note_id"])["body"] == ""

    assert delete_note(schema, note["note_id"])
    assert get_note(schema, note["note_id"]) is None
    assert not delete_note(schema, note["note_id"])

    with pytest.raises(ValueError):
        create_note(schema, title="   ")


def test_research_api_flow(client: TestClient, schema: psycopg.Connection) -> None:
    _seed_decision(schema)

    first = client.post(f"/api/research/archives/decision/{DAY.isoformat()}")
    assert first.status_code == 200
    assert first.json()["created"] is True
    archive_id = first.json()["item"]["archive_id"]

    again = client.post(f"/api/research/archives/decision/{DAY.isoformat()}")
    assert again.status_code == 200
    assert again.json()["created"] is False

    archives = client.get("/api/research/archives", params={"type": "decision"}).json()
    assert archives["count"] == 1
    assert archives["types"]["decision"] == "决策报告"

    created = client.post(
        "/api/research/notes",
        json={
            "title": "打板复盘",
            "body": "核心看分歧转一致",
            "tags": ["打板", "情绪"],
            "archive_id": archive_id,
            "symbol": AAA,
        },
    )
    assert created.status_code == 201
    note = created.json()
    assert note["trade_date"] == DAY.isoformat()
    assert note["stock_name"] == "平安银行"

    detail = client.get(f"/api/research/archives/{archive_id}").json()
    assert [row["note_id"] for row in detail["notes"]] == [note["note_id"]]

    notes = client.get("/api/research/notes", params={"q": "打板"}).json()
    assert notes["count"] == 1

    patched = client.patch(
        f"/api/research/notes/{note['note_id']}", json={"title": "打板复盘（次日）"}
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "打板复盘（次日）"

    assert client.get("/api/research/archives/99999").status_code == 404
    assert client.post("/api/research/archives/decision/2026-11-01").status_code == 404
    assert client.get("/api/research/archives", params={"type": "unknown"}).status_code == 400

    assert client.delete(f"/api/research/notes/{note['note_id']}").status_code == 204
    assert client.get(f"/api/research/notes/{note['note_id']}").status_code == 404
