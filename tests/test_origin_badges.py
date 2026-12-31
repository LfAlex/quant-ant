"""票 113：来源徽标 —— 四态映射、AI 写来源字段被拒、级联/回滚继承、列表过滤。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.core.config import get_settings
from quant.research_ai.publish import rollback
from quant.strategy.config import StrategyConfig, StrategyConfigError
from quant.strategy.origin import (
    BADGE_AI,
    BADGE_AI_EDITED,
    BADGE_AI_FACTOR,
    BADGE_MANUAL_AI,
    origin_badge,
    strategy_origin_payload,
)
from quant.strategy.store import save_strategy_config

SCHEMA = "origin_badge_test"
TABLES = ("strategy_config", "publish_record", "factor_registry")
BASE_DICT = {"name": "来源测试", "factors": [{"name": "momentum_20", "weight": 1.0, "pre": []}]}
BASE = StrategyConfig.from_dict(BASE_DICT)
EDITED_DICT = {**BASE_DICT, "selection": {"top_n": 20}}
EDITED = StrategyConfig.from_dict(EDITED_DICT)
AI_DICT = {"name": "AI 策略", "factors": [{"name": "ai_alpha", "weight": 1.0, "pre": []}]}
AI_CONFIG = StrategyConfig.from_dict(AI_DICT, known_factors={"ai_alpha"})


def _connect() -> psycopg.Connection:
    conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    with conn.cursor() as cur:
        cur.execute(f"SET search_path TO {SCHEMA}")
    return conn


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    conn: psycopg.Connection | None = None
    try:
        admin = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with admin.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑迁移脚本")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
        conn = _connect()
        yield conn
    finally:
        with contextlib.suppress(Exception), admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        admin.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


@pytest.fixture()
def db(pg: psycopg.Connection) -> Iterator[psycopg.Connection]:
    with pg.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
        cur.execute(
            "INSERT INTO factor_registry (name, category, func_name, version, status) "
            "VALUES ('momentum_20', 'tech', 'momentum', 1, 'active')"
        )
        cur.execute(
            "INSERT INTO factor_registry (name, category, func_name, version, status, source_type) "
            "VALUES ('ai_alpha', 'tech', 'momentum', 1, 'active', 'ai')"
        )
    yield pg


def _row(db: psycopg.Connection, strategy_id: int) -> tuple[Any, ...]:
    with db.cursor() as cur:
        cur.execute(
            "SELECT origin, last_editor, ai_campaign_id, ai_trial_id, version "
            "FROM strategy_config WHERE strategy_id = %s",
            (strategy_id,),
        )
        return cur.fetchone()


def test_badge_mapping_four_states() -> None:
    assert origin_badge("ai", "ai") == BADGE_AI
    assert origin_badge("ai", "manual") == BADGE_AI_EDITED
    assert origin_badge("manual", "ai") == BADGE_MANUAL_AI
    assert origin_badge("manual", "manual", has_ai_factor=True) == BADGE_AI_FACTOR
    assert origin_badge("manual", "manual", has_ai_factor=False) is None
    payload = strategy_origin_payload(
        config={"factors": [{"name": "ai_alpha", "weight": 1.0}]},
        origin="manual",
        last_editor="system",
        ai_factor_names={"ai_alpha"},
    )
    assert payload["origin_badge"] == BADGE_AI_FACTOR
    assert payload["has_ai_factor"] is True


def test_ai_cannot_write_origin_fields(db: psycopg.Connection) -> None:
    with pytest.raises(StrategyConfigError):
        StrategyConfig.from_dict({**BASE_DICT, "origin": "ai"})
    with pytest.raises(StrategyConfigError):
        StrategyConfig.from_dict({**BASE_DICT, "last_editor": "ai"})
    with pytest.raises(TypeError):
        save_strategy_config(db, BASE, origin="ai")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        save_strategy_config(db, BASE, last_editor="system")  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        save_strategy_config(db, BASE, source="factory")


def test_api_rejects_origin_field_in_config_body() -> None:
    app = create_app(repo=SimpleNamespace())
    client = TestClient(app)
    resp = client.post("/api/strategies", json={**BASE_DICT, "origin": "ai"})
    assert resp.status_code == 422
    assert "origin" in resp.text


def test_cascade_keeps_origin_and_marks_system(db: psycopg.Connection) -> None:
    saved = save_strategy_config(db, BASE, source="ai")
    with db.cursor() as cur:
        cur.execute(
            "UPDATE strategy_config SET ai_campaign_id = 99, ai_trial_id = 7 "
            "WHERE strategy_id = %s",
            (saved.strategy_id,),
        )
    assert _row(db, saved.strategy_id)[:4] == ("ai", "ai", 99, 7)

    bumped = save_strategy_config(db, EDITED, source="system")
    origin, last_editor, campaign_id, trial_id, version = _row(db, bumped.strategy_id)
    assert version == 2
    assert (origin, last_editor) == ("ai", "system")
    assert (campaign_id, trial_id) == (99, 7)


def test_rollback_inherits_origin(db: psycopg.Connection) -> None:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO strategy_config "
            "(name, version, config, lineage, status, origin, last_editor) "
            "VALUES (%s, 1, %s, %s, 'retired', 'ai', 'manual') RETURNING strategy_id",
            (BASE.name, Jsonb(BASE.to_dict()), Jsonb({"config_hash": BASE.config_hash})),
        )
        cur.execute(
            "INSERT INTO strategy_config "
            "(name, version, config, lineage, status, origin, last_editor) "
            "VALUES (%s, 2, %s, %s, 'active', 'ai', 'ai') RETURNING strategy_id",
            (EDITED.name, Jsonb(EDITED.to_dict()), Jsonb({"config_hash": EDITED.config_hash})),
        )
    result = rollback(
        db,
        name=BASE.name,
        owner_id=None,
        to_version=1,
        actor="alice",
        reason="回滚到基线",
        confirm=True,
        now=datetime(2026, 12, 12, 9, 0, tzinfo=UTC),
    )
    assert result.created is True
    origin, last_editor, campaign_id, trial_id, version = _row(db, result.strategy_id)
    assert version == 3
    assert (origin, last_editor) == ("ai", "manual")
    assert (campaign_id, trial_id) == (None, None)


def test_strategy_and_factor_filters(db: psycopg.Connection, tmp_path: Any) -> None:
    manual = save_strategy_config(db, BASE)
    save_strategy_config(db, AI_CONFIG, source="ai")
    ai_latest = save_strategy_config(
        db,
        StrategyConfig.from_dict(
            {**AI_DICT, "selection": {"top_n": 20}}, known_factors={"ai_alpha"}
        ),
        source="manual",
    )
    repo = PgRepository(tmp_path, connect_fn=_connect)

    names = {row["name"] for row in repo.list_strategies(origin="ai")}
    assert names == {AI_CONFIG.name}
    ai_rows = repo.list_strategies(has_ai_factor=True)
    assert {row["name"] for row in ai_rows} == {AI_CONFIG.name}
    assert manual.strategy_id not in {row["strategy_id"] for row in ai_rows}
    manual_rows = repo.list_strategies(last_editor="manual")
    assert {row["name"] for row in manual_rows} == {BASE.name, AI_CONFIG.name}

    detail = repo.get_strategy(ai_latest.strategy_id)
    assert detail["origin"] == "ai"
    assert detail["last_editor"] == "manual"
    assert detail["origin_badge"] == BADGE_AI_EDITED
    assert detail["has_ai_factor"] is True

    factors = repo.factors(origin="ai")
    assert [item["name"] for item in factors] == ["ai_alpha"]
    assert factors[0]["origin_badge"] == BADGE_AI
    assert repo.factors(origin="manual") == []
