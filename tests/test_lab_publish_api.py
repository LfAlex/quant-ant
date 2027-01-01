"""票 112：发布、审批、回滚与锁箱 API —— 预览门禁、降级审批、审计与重复开锁箱。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.api.app import create_app
from quant.api.routers.lab import lab_conn
from quant.core.config import get_settings
from quant.strategy.config import StrategyConfig

SCHEMA = "lab_publish_test"
TABLES = (
    "strategy_config",
    "research_campaign",
    "research_generation",
    "research_snapshot",
    "research_trial",
    "research_artifact",
    "research_metric",
    "publish_record",
    "publish_approval",
    "research_lockbox_access",
    "app_audit_log",
    "factor_registry",
    "factor_version",
)
PROTOCOL = {
    "research_window": ["2026-01-05", "2026-06-30"],
    "select_window": ["2026-07-01", "2026-09-30"],
    "min_coverage": 0.9,
    "seed": 7,
}
ALICE = {"user_id": 101, "username": "alice", "is_super": False, "must_change_password": False}
BOB = {"user_id": 202, "username": "bob", "is_super": False, "must_change_password": False}
ROOT = {"user_id": 1, "username": "root", "is_super": True, "must_change_password": False}
USERS = {"alice": ALICE, "bob": BOB, "root": ROOT}
BASE_DICT = {"name": "研究发布", "factors": [{"name": "momentum_20", "weight": 1.0, "pre": []}]}
BASE = StrategyConfig.from_dict(BASE_DICT)
BASE_HASH = BASE.config_hash
CANDIDATE_DICT = {**BASE_DICT, "selection": {"top_n": 20}}
CANDIDATE = StrategyConfig.from_dict(CANDIDATE_DICT)
CANDIDATE_HASH = CANDIDATE.config_hash
HUMAN = StrategyConfig.from_dict({**BASE_DICT, "selection": {"max_weight": 0.5}})
HUMAN_HASH = HUMAN.config_hash


def _headers(user: str) -> dict[str, str]:
    return {"X-Test-User": user}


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
            "INSERT INTO factor_version "
            "(factor_name, version, source, spec, dsl_hash, status, created_by) "
            "VALUES ('momentum_20', 1, 'manual', %s, 'dsl', 'active', 'tester')",
            (Jsonb({"field": "close"}),),
        )
    yield pg


@pytest.fixture()
def client(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("QUANT_RESEARCH_AI_ENABLED", "true")
    monkeypatch.setenv("QUANT_RESEARCH_PUBLISH_ENABLED", "true")
    get_settings.cache_clear()
    app = create_app(repo=SimpleNamespace())

    @app.middleware("http")
    async def _inject_user(request: Any, call_next: Any) -> Any:
        user = USERS.get(request.headers.get("x-test-user") or "")
        if user is not None:
            request.state.user = user
        return await call_next(request)

    app.dependency_overrides[lab_conn] = lambda: db
    yield TestClient(app)
    get_settings.cache_clear()


def _seed_strategy(db: psycopg.Connection, *, config: StrategyConfig = BASE) -> int:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO strategy_config "
            "(name, version, config, lineage, status, owner_id, origin, last_editor, source) "
            "VALUES (%s, 1, %s, %s, 'active', %s, 'manual', 'manual', 'manual') "
            "RETURNING strategy_id",
            (
                config.name,
                Jsonb(config.to_dict()),
                Jsonb({"config_hash": config.config_hash}),
                ALICE["user_id"],
            ),
        )
        return int(cur.fetchone()[0])


def _create_campaign(client: TestClient, *, user: str = "alice") -> int:
    resp = client.post(
        "/api/lab/campaigns",
        headers=_headers(user),
        json={
            "name": "发布测试",
            "goal": "验证发布链路",
            "protocol": PROTOCOL,
            "base_strategy": BASE.name,
        },
    )
    assert resp.status_code == 201, resp.text
    return int(resp.json()["campaign_id"])


def _seed_snapshot(
    db: psycopg.Connection,
    *,
    campaign_id: int,
    strategy_id: int,
    config: StrategyConfig = BASE,
) -> int:
    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_snapshot
              (campaign_id, strategy_id, strategy_version, config_hash, config,
               factor_versions, data_snapshot_date, data_fingerprint, rule_set_hash,
               protocol, protocol_hash, content_hash, created_by)
            VALUES (%s, %s, 1, %s, %s, %s, '2026-12-01', 'fp', 'rule',
                    %s, 'proto', %s, 'alice')
            RETURNING snapshot_id
            """,
            (
                campaign_id,
                strategy_id,
                config.config_hash,
                Jsonb(config.to_dict()),
                Jsonb({"momentum_20": 1}),
                Jsonb(PROTOCOL),
                f"content-{uuid4().hex}",
            ),
        )
        return int(cur.fetchone()[0])


def _seed_trial(
    db: psycopg.Connection,
    *,
    campaign_id: int,
    snapshot_id: int,
    config: StrategyConfig = CANDIDATE,
    status: str = "scored",
    spec: str = "spec-1",
    artifact: bool = True,
) -> int:
    with db.cursor() as cur:
        cur.execute(
            "SELECT generation_id FROM research_generation WHERE campaign_id = %s",
            (campaign_id,),
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                "INSERT INTO research_generation (campaign_id, generation_no) "
                "VALUES (%s, 1) RETURNING generation_id",
                (campaign_id,),
            )
            generation_id = int(cur.fetchone()[0])
        else:
            generation_id = int(row[0])
        cur.execute(
            """
            INSERT INTO research_trial
              (campaign_id, generation_id, snapshot_id, action_type, spec_hash,
               resolved_config, resolved_config_hash, config_schema_version, status)
            VALUES (%s, %s, %s, 'patch', %s, %s, %s, 1, %s)
            RETURNING trial_id
            """,
            (
                campaign_id,
                generation_id,
                snapshot_id,
                spec,
                Jsonb(config.to_dict()),
                config.config_hash,
                status,
            ),
        )
        trial_id = int(cur.fetchone()[0])
        if artifact:
            cur.execute(
                "INSERT INTO research_artifact "
                "(trial_id, kind, uri, schema_version, content_hash) "
                "VALUES (%s, 'trial_result', 'file:///tmp/result', 'v1', %s)",
                (trial_id, uuid4().hex),
            )
        return trial_id


def _setup(db: psycopg.Connection, client: TestClient) -> dict[str, int]:
    strategy_id = _seed_strategy(db)
    campaign_id = _create_campaign(client)
    snapshot_id = _seed_snapshot(db, campaign_id=campaign_id, strategy_id=strategy_id)
    trial_id = _seed_trial(db, campaign_id=campaign_id, snapshot_id=snapshot_id)
    return {
        "strategy_id": strategy_id,
        "campaign_id": campaign_id,
        "snapshot_id": snapshot_id,
        "trial_id": trial_id,
    }


def _create_approval(
    client: TestClient,
    *,
    snapshot_id: int,
    trial_id: int,
    note: str = "同意发布",
    confirm: bool = True,
    user: str = "alice",
) -> Any:
    return client.post(
        "/api/lab/publish/approvals",
        headers=_headers(user),
        json={
            "snapshot_id": snapshot_id,
            "trial_id": trial_id,
            "approval_note": note,
            "confirm": confirm,
        },
    )


def _publish_candidate(
    client: TestClient, ids: dict[str, int], *, mode: str = "normal"
) -> dict[str, Any]:
    approval = _create_approval(client, snapshot_id=ids["snapshot_id"], trial_id=ids["trial_id"])
    assert approval.status_code == 201, approval.text
    resp = client.post(
        "/api/lab/publish",
        headers=_headers("alice"),
        json={
            "snapshot_id": ids["snapshot_id"],
            "trial_id": ids["trial_id"],
            "approval_id": approval.json()["approval_id"],
            "mode": mode,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _error_code(resp: Any) -> str:
    return str(resp.json()["detail"]["code"])


def _active(db: psycopg.Connection) -> tuple[int, dict[str, Any], str]:
    with db.cursor() as cur:
        cur.execute(
            "SELECT version, config, lineage->>'config_hash' FROM strategy_config "
            "WHERE name = %s AND status = 'active'",
            (BASE.name,),
        )
        row = cur.fetchone()
    assert row is not None
    return int(row[0]), dict(row[1]), str(row[2])


def test_switch_drill(db, client, monkeypatch):
    headers = _headers("alice")
    monkeypatch.setenv("QUANT_RESEARCH_AI_ENABLED", "false")
    get_settings.cache_clear()
    assert client.get("/api/lab/campaigns", headers=headers).status_code == 503
    monkeypatch.setenv("QUANT_RESEARCH_AI_ENABLED", "true")
    monkeypatch.setenv("QUANT_RESEARCH_PUBLISH_ENABLED", "false")
    monkeypatch.setenv("QUANT_RESEARCH_MODEL_ENABLED", "false")
    get_settings.cache_clear()
    ids = _setup(db, client)
    body = {"snapshot_id": ids["snapshot_id"], "trial_id": ids["trial_id"]}
    assert client.post("/api/lab/publish/preview", headers=headers, json=body).status_code == 200
    response = client.post("/api/lab/publish", headers=headers, json={**body, "approval_id": 1})
    assert response.status_code == 403
    monkeypatch.setenv("QUANT_RESEARCH_AI_ENABLED", "false")
    get_settings.cache_clear()
    assert client.get("/api/lab/campaigns", headers=headers).status_code == 503
    assert db.execute("SELECT count(*) FROM publish_record").fetchone()[0] == 0


def test_preview_approval_publish_and_list(db: psycopg.Connection, client: TestClient) -> None:
    ids = _setup(db, client)
    preview = client.post(
        "/api/lab/publish/preview",
        headers=_headers("alice"),
        json={"snapshot_id": ids["snapshot_id"], "trial_id": ids["trial_id"]},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["blocking"] == []
    assert body["warnings"] == []
    assert body["diff"], "候选与基线应至少有一个字段不同"
    assert body["final_config_hash"] == CANDIDATE_HASH
    assert body["active_version"] == 1

    missing_confirm = _create_approval(
        client, snapshot_id=ids["snapshot_id"], trial_id=ids["trial_id"], confirm=False
    )
    assert missing_confirm.status_code == 409
    assert _error_code(missing_confirm) == "APPROVAL_REQUIRED"

    blank_note = _create_approval(
        client, snapshot_id=ids["snapshot_id"], trial_id=ids["trial_id"], note="   "
    )
    assert blank_note.status_code == 422
    assert _error_code(blank_note) == "INVALID_VALUE"

    approval = _create_approval(client, snapshot_id=ids["snapshot_id"], trial_id=ids["trial_id"])
    assert approval.status_code == 201, approval.text
    approval_body = approval.json()
    assert approval_body["approval_mode"] == "degraded_single"
    assert approval_body["approval_by"] == "alice"

    no_approval = client.post(
        "/api/lab/publish",
        headers=_headers("alice"),
        json={"snapshot_id": ids["snapshot_id"], "trial_id": ids["trial_id"]},
    )
    assert no_approval.status_code == 422

    unknown_approval = client.post(
        "/api/lab/publish",
        headers=_headers("alice"),
        json={
            "snapshot_id": ids["snapshot_id"],
            "trial_id": ids["trial_id"],
            "approval_id": 999999,
        },
    )
    assert unknown_approval.status_code == 404
    assert _error_code(unknown_approval) == "APPROVAL_NOT_FOUND"

    mismatch = client.post(
        "/api/lab/publish",
        headers=_headers("alice"),
        json={
            "snapshot_id": ids["snapshot_id"],
            "approval_id": approval_body["approval_id"],
        },
    )
    assert mismatch.status_code == 409
    assert _error_code(mismatch) == "APPROVAL_MISMATCH"

    published = client.post(
        "/api/lab/publish",
        headers=_headers("alice"),
        json={
            "snapshot_id": ids["snapshot_id"],
            "trial_id": ids["trial_id"],
            "approval_id": approval_body["approval_id"],
        },
    )
    assert published.status_code == 200, published.text
    result = published.json()
    assert result["version"] == 2
    assert result["previous_version"] == 1
    assert result["config_hash"] == CANDIDATE_HASH
    assert result["approval_mode"] == "degraded_single"
    assert result["created"] is True
    assert result["effective_from"] in {
        str(date.today()),
        str(date.today() + timedelta(days=1)),
    }

    version, config, lineage_hash = _active(db)
    assert version == 2
    assert lineage_hash == CANDIDATE_HASH
    assert StrategyConfig.from_dict(config).selection.top_n == 20

    replay = client.post(
        "/api/lab/publish",
        headers=_headers("alice"),
        json={
            "snapshot_id": ids["snapshot_id"],
            "trial_id": ids["trial_id"],
            "approval_id": approval_body["approval_id"],
        },
    )
    assert replay.status_code == 200
    assert replay.json()["created"] is False
    assert replay.json()["publish_id"] == result["publish_id"]

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM strategy_config WHERE name = %s", (BASE.name,))
        assert int(cur.fetchone()[0]) == 2
        cur.execute(
            "SELECT approval_mode, approval_by, published_by, mode "
            "FROM publish_record WHERE publish_id = %s",
            (result["publish_id"],),
        )
        assert cur.fetchone() == ("degraded_single", "alice", "alice", "normal")
        cur.execute(
            "SELECT action, count(*) FROM app_audit_log "
            "WHERE action IN ('publish_approval', 'publish') GROUP BY action"
        )
        assert {row[0]: int(row[1]) for row in cur.fetchall()} == {
            "publish_approval": 1,
            "publish": 2,
        }

    listed = client.get(
        "/api/lab/publish", headers=_headers("alice"), params={"strategy": BASE.name}
    )
    assert listed.status_code == 200
    listing = listed.json()
    assert listing["total"] == 1
    assert listing["items"][0]["approval_mode"] == "degraded_single"
    assert listing["items"][0]["to_version"] == 2
    assert listing["items"][0]["campaign_id"] == ids["campaign_id"]
    assert listing["items"][0]["origin"] == "manual"
    assert listing["items"][0]["last_editor"] == "ai"
    assert listing["items"][0]["origin_badge"] == "人工策略 · AI 调整"


def test_preview_blocking_rejects_publish(db: psycopg.Connection, client: TestClient) -> None:
    ids = _setup(db, client)
    failed_trial = _seed_trial(
        db,
        campaign_id=ids["campaign_id"],
        snapshot_id=ids["snapshot_id"],
        status="failed",
        spec="spec-failed",
        artifact=False,
    )
    no_artifact = _seed_trial(
        db,
        campaign_id=ids["campaign_id"],
        snapshot_id=ids["snapshot_id"],
        spec="spec-no-artifact",
        artifact=False,
    )
    preview = client.post(
        "/api/lab/publish/preview",
        headers=_headers("alice"),
        json={"snapshot_id": ids["snapshot_id"], "trial_id": failed_trial},
    )
    assert preview.status_code == 200
    codes = {item["code"] for item in preview.json()["blocking"]}
    assert "TRIAL_NOT_SCORED" in codes
    assert "ARTIFACT_MISSING" in codes

    preview = client.post(
        "/api/lab/publish/preview",
        headers=_headers("alice"),
        json={"snapshot_id": ids["snapshot_id"], "trial_id": no_artifact},
    )
    codes = {item["code"] for item in preview.json()["blocking"]}
    assert codes == {"ARTIFACT_MISSING"}

    approval = _create_approval(client, snapshot_id=ids["snapshot_id"], trial_id=failed_trial)
    assert approval.status_code == 201
    rejected = client.post(
        "/api/lab/publish",
        headers=_headers("alice"),
        json={
            "snapshot_id": ids["snapshot_id"],
            "trial_id": failed_trial,
            "approval_id": approval.json()["approval_id"],
        },
    )
    assert rejected.status_code == 409
    assert _error_code(rejected) == "PUBLISH_BLOCKED"
    blocking = rejected.json()["detail"]["detail"]["blocking"]
    assert {item["code"] for item in blocking} >= {"TRIAL_NOT_SCORED", "ARTIFACT_MISSING"}

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM publish_record")
        assert int(cur.fetchone()[0]) == 0
    assert _active(db)[0] == 1


def test_rebase_preview_and_publish_keeps_human_change(
    db: psycopg.Connection, client: TestClient
) -> None:
    ids = _setup(db, client)
    with db.cursor() as cur:
        cur.execute(
            "UPDATE strategy_config SET status = 'retired' WHERE name = %s AND status = 'active'",
            (BASE.name,),
        )
        cur.execute(
            "INSERT INTO strategy_config "
            "(name, version, config, lineage, status, owner_id, origin, last_editor, source) "
            "VALUES (%s, 2, %s, %s, 'active', %s, 'manual', 'manual', 'manual')",
            (
                BASE.name,
                Jsonb(HUMAN.to_dict()),
                Jsonb({"config_hash": HUMAN_HASH}),
                ALICE["user_id"],
            ),
        )

    normal = client.post(
        "/api/lab/publish/preview",
        headers=_headers("alice"),
        json={"snapshot_id": ids["snapshot_id"], "trial_id": ids["trial_id"]},
    )
    assert normal.status_code == 200
    assert "BASELINE_CHANGED" in {item["code"] for item in normal.json()["blocking"]}

    rebase = client.post(
        "/api/lab/publish/preview",
        headers=_headers("alice"),
        json={
            "snapshot_id": ids["snapshot_id"],
            "trial_id": ids["trial_id"],
            "mode": "rebase",
        },
    )
    assert rebase.status_code == 200, rebase.text
    preview = rebase.json()
    assert preview["blocking"] == []
    assert preview["rebased"] is True
    assert preview["warnings"][0]["code"] == "REBASE_APPLIED"
    assert preview["active_version"] == 2
    assert preview["final_config_hash"] not in {CANDIDATE_HASH, HUMAN_HASH}
    assert any(change["path"] == "selection.top_n" for change in preview["diff"])

    result = _publish_candidate(client, ids, mode="rebase")
    assert result["version"] == 3
    assert result["previous_version"] == 2
    assert result["mode"] == "rebase"
    version, config, lineage_hash = _active(db)
    assert version == 3
    assert lineage_hash == result["config_hash"]
    final = StrategyConfig.from_dict(config)
    assert final.selection.top_n == 20
    assert final.selection.max_weight == pytest.approx(0.5)


def test_owner_isolation_for_publish(db: psycopg.Connection, client: TestClient) -> None:
    ids = _setup(db, client)
    for path, payload in (
        (
            "/api/lab/publish/preview",
            {"snapshot_id": ids["snapshot_id"], "trial_id": ids["trial_id"]},
        ),
        (
            "/api/lab/publish/approvals",
            {
                "snapshot_id": ids["snapshot_id"],
                "trial_id": ids["trial_id"],
                "approval_note": "越权",
                "confirm": True,
            },
        ),
    ):
        resp = client.post(path, headers=_headers("bob"), json=payload)
        assert resp.status_code == 403, resp.text
        assert _error_code(resp) == "BASELINE_FORBIDDEN"

    _publish_candidate(client, ids)
    bob_list = client.get("/api/lab/publish", headers=_headers("bob"))
    assert bob_list.status_code == 200
    assert bob_list.json()["total"] == 0
    alice_list = client.get("/api/lab/publish", headers=_headers("alice"))
    assert alice_list.json()["total"] == 1
    root_list = client.get("/api/lab/publish", headers=_headers("root"))
    assert root_list.json()["total"] == 1

    bob_rollback = client.post(
        "/api/lab/rollback",
        headers=_headers("bob"),
        json={"name": BASE.name, "to_version": 1, "reason": "越权回滚", "confirm": True},
    )
    assert bob_rollback.status_code == 403
    assert _error_code(bob_rollback) == "BASELINE_FORBIDDEN"


def test_rollback_creates_version_and_audit(db: psycopg.Connection, client: TestClient) -> None:
    ids = _setup(db, client)
    published = _publish_candidate(client, ids)
    assert published["version"] == 2

    noop = client.post(
        "/api/lab/rollback",
        headers=_headers("alice"),
        json={"name": BASE.name, "to_version": 2, "reason": "回滚到当前版本", "confirm": True},
    )
    assert noop.status_code == 409
    assert _error_code(noop) == "ROLLBACK_NOOP"

    rollback = client.post(
        "/api/lab/rollback",
        headers=_headers("alice"),
        json={
            "name": BASE.name,
            "to_version": 1,
            "reason": "新配置未达预期，回滚",
            "confirm": True,
        },
    )
    assert rollback.status_code == 200, rollback.text
    result = rollback.json()
    assert result["version"] == 3
    assert result["previous_version"] == 2
    assert result["mode"] == "rollback"
    assert result["approval_mode"] == "degraded_single"
    assert result["config_hash"] == BASE_HASH
    assert _active(db)[0] == 3

    with db.cursor() as cur:
        cur.execute(
            "SELECT snapshot_id, mode, approval_mode FROM publish_record WHERE publish_id = %s",
            (result["publish_id"],),
        )
        assert cur.fetchone() == (None, "rollback", "degraded_single")
        cur.execute(
            "SELECT detail->>'version' FROM app_audit_log WHERE action = 'publish_rollback'"
        )
        assert cur.fetchone()[0] == "3"

    replay = client.post(
        "/api/lab/rollback",
        headers=_headers("alice"),
        json={"name": BASE.name, "to_version": 1, "reason": "再次回滚", "confirm": True},
    )
    assert replay.status_code == 200
    assert replay.json()["created"] is False
    assert replay.json()["publish_id"] == result["publish_id"]

    missing = client.post(
        "/api/lab/rollback",
        headers=_headers("alice"),
        json={"name": BASE.name, "to_version": 99, "reason": "目标不存在", "confirm": True},
    )
    assert missing.status_code == 404
    assert _error_code(missing) == "ROLLBACK_TARGET_NOT_FOUND"

    blank = client.post(
        "/api/lab/rollback",
        headers=_headers("alice"),
        json={"name": BASE.name, "to_version": 1, "reason": "   ", "confirm": True},
    )
    assert blank.status_code == 422
    assert _error_code(blank) == "INVALID_VALUE"


def test_lockbox_requires_confirm_and_marks_repeat(
    db: psycopg.Connection, client: TestClient
) -> None:
    ids = _setup(db, client)
    path = f"/api/lab/campaigns/{ids['campaign_id']}/lockbox"
    payload = {
        "trial_id": ids["trial_id"],
        "reason": "首次查看锁箱指标",
        "metric_names": ["sharpe", "max_drawdown", "sharpe"],
    }
    no_confirm = client.post(path, headers=_headers("alice"), json=payload)
    assert no_confirm.status_code == 409
    assert _error_code(no_confirm) == "LOCKBOX_CONFIRM_REQUIRED"
    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM research_lockbox_access")
        assert int(cur.fetchone()[0]) == 0

    first = client.post(path, headers=_headers("alice"), json={**payload, "confirm": True})
    assert first.status_code == 201, first.text
    first_body = first.json()
    assert first_body["access_no"] == 1
    assert first_body["repeat"] is False
    assert first_body["invalidated_access_id"] is None
    assert first_body["metric_names"] == ["sharpe", "max_drawdown"]
    assert first_body["snapshot_id"] == ids["snapshot_id"]
    assert first_body["granted_by"] == "alice"

    short = client.post(
        path,
        headers=_headers("alice"),
        json={**payload, "reason": "再看", "confirm": True},
    )
    assert short.status_code == 422
    assert _error_code(short) == "LOCKBOX_REASON_TOO_SHORT"

    second = client.post(
        path,
        headers=_headers("alice"),
        json={
            **payload,
            "reason": "候选已修改，需要重新查看锁箱验证新假设",
            "confirm": True,
        },
    )
    assert second.status_code == 201, second.text
    second_body = second.json()
    assert second_body["access_no"] == 2
    assert second_body["repeat"] is True
    assert second_body["invalidated_access_id"] == first_body["access_id"]

    with db.cursor() as cur:
        cur.execute(
            "SELECT access_no, supersedes_access_id, granted_by FROM research_lockbox_access "
            "ORDER BY access_id"
        )
        rows = cur.fetchall()
        assert rows == [
            (1, None, "alice"),
            (2, first_body["access_id"], "alice"),
        ]
        cur.execute("SELECT count(*) FROM app_audit_log WHERE action = 'lockbox_access'")
        assert int(cur.fetchone()[0]) == 2

    forbidden = client.post(path, headers=_headers("bob"), json={**payload, "confirm": True})
    assert forbidden.status_code == 403
    assert _error_code(forbidden) == "BASELINE_FORBIDDEN"
