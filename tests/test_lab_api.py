"""票 111：`/api/lab` 研究核心端点 —— 开关、权限隔离、错误码、报告与回填。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.api.app import create_app
from quant.api.routers.lab import lab_conn
from quant.core.config import get_settings
from quant.strategy.config import StrategyConfig
from quant.strategy.factory import factory_config_dicts

SCHEMA = "lab_api_test"
TABLES = (
    "strategy_signal",
    "strategy_config",
    "trade_calendar",
    "task_definition",
    "task_run",
    "task_run_dependency",
    "task_work_item",
    "task_log",
    "research_campaign",
    "research_generation",
    "research_action",
    "research_trial",
    "research_snapshot",
    "research_metric",
    "research_artifact",
    "factor_version",
    "factor_value_manifest",
    "factor_backfill_job",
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
TEMPLATE = factory_config_dicts()[0]
BASE_CONFIG = TEMPLATE
BASE_HASH = StrategyConfig.from_dict(TEMPLATE).config_hash
TOP_N = StrategyConfig.from_dict(TEMPLATE).selection.top_n


def _cookies(user: str) -> dict[str, str]:
    """用请求头模拟已登录用户；鉴权中间件本身由票 91 的测试覆盖。"""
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
def db(pg: psycopg.Connection) -> psycopg.Connection:
    with pg.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
    return pg


@pytest.fixture()
def client(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("QUANT_RESEARCH_AI_ENABLED", "true")
    # 其他夹具可能已用默认开关实例化并缓存了 Settings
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


def _seed_strategy(db: psycopg.Connection, name: str, owner: int) -> int:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status, owner_id) "
            "VALUES (%s, 1, %s, %s, 'active', %s) RETURNING strategy_id",
            (name, Jsonb(BASE_CONFIG), Jsonb({"config_hash": BASE_HASH}), owner),
        )
        return int(cur.fetchone()[0])


def _create_campaign(
    client: TestClient, token: str = "alice", base: str = "策略-alice", **extra: Any
) -> dict[str, Any]:
    body = {
        "name": "研究项目",
        "goal": "验证动量增强",
        "protocol": PROTOCOL,
        "base_strategy": base,
        **extra,
    }
    response = client.post("/api/lab/campaigns", json=body, headers=_cookies(token))
    return response


def _start(client: TestClient, campaign_id: int, token: str = "alice") -> dict[str, Any]:
    return client.post(f"/api/lab/campaigns/{campaign_id}/start", headers=_cookies(token))


def _seed_snapshot(
    db: psycopg.Connection, campaign_id: int, strategy_id: int, tag: str = "c1"
) -> int:
    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_snapshot
              (campaign_id, strategy_id, strategy_version, config_hash, config,
               factor_versions, data_snapshot_date, data_fingerprint, rule_set_hash,
               protocol, protocol_hash, content_hash, created_by)
            VALUES (%s, %s, 1, %s, %s, %s, '2026-01-05', 'fp', 'rule',
                    %s, 'proto', %s, 'alice')
            RETURNING snapshot_id
            """,
            (
                campaign_id,
                strategy_id,
                BASE_HASH,
                Jsonb(BASE_CONFIG),
                Jsonb({"mom_20": 1}),
                Jsonb(PROTOCOL),
                f"content-{tag}",
            ),
        )
        return int(cur.fetchone()[0])


def _action_body(action: str, payload: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "schema_version": "research-action-v1",
        "action": action,
        "payload": payload,
        **extra,
    }


def test_campaign_create_list_and_transitions(client: TestClient, db: psycopg.Connection) -> None:
    _seed_strategy(db, "策略-alice", ALICE["user_id"])

    created = _create_campaign(client)
    assert created.status_code == 201, created.text
    campaign = created.json()
    campaign_id = campaign["campaign_id"]
    assert campaign["status"] == "draft"
    assert campaign["owner_id"] == ALICE["user_id"]
    assert campaign["base_strategy_name"] == "策略-alice"
    assert campaign["protocol"]["seed"] == 7
    assert campaign["trials_total"] == 0

    listed = client.get("/api/lab/campaigns", headers=_cookies("alice"))
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["trial_count"] == 0

    paused = client.post(f"/api/lab/campaigns/{campaign_id}/pause", headers=_cookies("alice"))
    assert paused.status_code == 409
    assert paused.json()["detail"]["code"] == "INVALID_TRANSITION"

    started = _start(client, campaign_id)
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["status"] == "running"
    assert body["current_generation"]["status"] == "open"
    assert body["current_generation"]["generation_no"] == 1

    again = _start(client, campaign_id)
    assert again.status_code == 200
    assert again.json()["current_generation"]["generation_no"] == 1

    usage = client.get("/api/lab/usage", headers=_cookies("alice"))
    assert usage.status_code == 200
    item = usage.json()["items"][0]
    assert item["campaign_id"] == campaign_id
    assert item["level"] == "ok"

    stopped = client.post(f"/api/lab/campaigns/{campaign_id}/stop", headers=_cookies("alice"))
    assert stopped.status_code == 200, stopped.text
    final = stopped.json()
    assert final["status"] == "awaiting_review"
    assert final["current_generation"]["status"] == "stopped"


def test_owner_isolation(client: TestClient, db: psycopg.Connection) -> None:
    _seed_strategy(db, "策略-alice", ALICE["user_id"])
    _seed_strategy(db, "策略-bob", BOB["user_id"])
    created = _create_campaign(client)
    assert created.status_code == 201
    campaign_id = created.json()["campaign_id"]

    no_user = client.get("/api/lab/campaigns")
    assert no_user.status_code == 200
    assert no_user.json()["total"] == 1

    bob_list = client.get("/api/lab/campaigns", headers=_cookies("bob"))
    assert bob_list.status_code == 200
    assert bob_list.json()["total"] == 0

    bob_get = client.get(f"/api/lab/campaigns/{campaign_id}", headers=_cookies("bob"))
    assert bob_get.status_code == 403
    assert bob_get.json()["detail"]["code"] == "BASELINE_FORBIDDEN"

    bob_create = _create_campaign(client, token="bob", base="策略-alice")
    assert bob_create.status_code == 403
    assert bob_create.json()["detail"]["code"] == "BASELINE_FORBIDDEN"

    alice_create = _create_campaign(client)
    assert alice_create.status_code == 201

    root_list = client.get("/api/lab/campaigns", headers=_cookies("root"))
    assert root_list.status_code == 200
    assert root_list.json()["total"] == 2
    root_get = client.get(f"/api/lab/campaigns/{campaign_id}", headers=_cookies("root"))
    assert root_get.status_code == 200

    for missing in (999_999,):
        not_found = client.get(f"/api/lab/campaigns/{missing}", headers=_cookies("alice"))
        assert not_found.status_code == 404
        assert not_found.json()["detail"]["code"] == "CAMPAIGN_NOT_FOUND"


def test_position_training_accounted_and_observing(client, db):
    import numpy as np
    import pandas as pd

    from quant.research_ai.rl.position import train

    db.execute("CREATE TEMP TABLE rl_training_run (LIKE public.rl_training_run INCLUDING ALL)")
    strategy = _seed_strategy(db, "策略-alice", ALICE["user_id"])
    campaign = _create_campaign(client).json()["campaign_id"]
    assert _start(client, campaign).status_code == 200
    snapshot = _seed_snapshot(db, campaign, strategy)
    rng = np.random.default_rng(11)
    frame = pd.DataFrame(
        rng.normal(size=(300, 20)), index=pd.bdate_range("2023-01-01", periods=300)
    )
    behavior = pd.Series(rng.uniform(size=300), index=frame.index)
    result = train(
        db, campaign, snapshot, frame, behavior, lambda series: float(series.mean()), episodes=3
    )
    assert result["status"] == "observing" and not result["publishable"]
    path = f"/api/lab/campaigns/{campaign}/position-runs"
    report = client.get(path, headers=_cookies("alice")).json()["runs"][0]
    assert report["eff_trials"] == 3 and not report["publishable"]
    assert "近似" in report["notice"]
    assert client.get(path, headers=_cookies("bob")).status_code >= 400
    assert db.execute("SELECT eff_trials FROM rl_training_run").fetchone()[0] == 3
    assert (
        db.execute(
            "SELECT usage FROM research_campaign WHERE campaign_id=%s", (campaign,)
        ).fetchone()[0]["trials"]
        == 3
    )


def test_paper_comparison_does_not_promote(client, db):
    from quant.portfolio.paper import PaperSettings, paper_cost_model

    for table in (
        "paper_portfolio",
        "paper_portfolio_nav",
        "paper_portfolio_trade",
        "next_day_confirm",
    ):
        db.execute(f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING ALL)")
    ids = [_seed_strategy(db, name, ALICE["user_id"]) for name in ("对照", "候选")]
    db.execute(
        "INSERT INTO trade_calendar(cal_date,is_open) VALUES "
        "('2026-01-05',true), ('2026-01-06',true) ON CONFLICT DO NOTHING"
    )
    for i, sid in enumerate(ids):
        model = paper_cost_model(PaperSettings(slippage=0.001 * i))
        db.execute(
            "INSERT INTO paper_portfolio(portfolio_id,strategy_id,name,params) "
            "VALUES (%s,%s,'test',%s)",
            (i + 1, sid, Jsonb({"cost_model": model})),
        )
        db.execute(
            "INSERT INTO paper_portfolio_nav(portfolio_id,trade_date,nav) "
            "VALUES (%s,'2026-01-05',100),(%s,'2026-01-06',%s)",
            (i + 1, i + 1, 100 + 3 * i),
        )
    for index in range(4):
        db.execute(
            "INSERT INTO strategy_signal(strategy_id,trade_date,symbol,score) "
            "VALUES (%s,'2026-01-05',%s,%s)",
            (ids[0], str(index), index),
        )
        realized = {
            "next_date": "2026-01-06" if index < 3 else "2026-01-07",
            "next_return": -index / 100,
        }
        db.execute(
            "INSERT INTO next_day_confirm(strategy_id,trade_date,symbol,realized) "
            "VALUES (%s,'2026-01-05',%s,%s)",
            (ids[0], str(index), Jsonb(realized)),
        )
    params = {"baseline": ids[0], "candidate": ids[1]}
    result = client.get("/api/lab/shadow", params=params, headers=_cookies("alice"))
    assert result.status_code == 200, result.text
    report = result.json()
    assert report["daily"][-1]["alert"]
    assert report["buckets"] == {"above": 1, "below": 0, "within": 0, "unavailable": 1}
    assert report["daily"][0]["baseline"]["ic"] is None
    assert report["daily"][-1]["baseline"]["ic"] == pytest.approx(-1)
    assert report["daily"][-1]["baseline"]["ic_n"] == 3
    assert report["cost_parameters"][0] != report["cost_parameters"][1]
    assert not report["promotion"]["eligible"]
    assert client.get("/api/lab/shadow", params=params, headers=_cookies("bob")).status_code >= 400


def test_bandit_enters_normal_trial(client, db):
    strategy = _seed_strategy(db, "策略-alice", ALICE["user_id"])
    campaign = _create_campaign(client).json()["campaign_id"]
    assert _start(client, campaign).status_code == 200
    snapshot = _seed_snapshot(db, campaign, strategy)
    result = client.post(
        "/api/lab/autotune/bandit",
        headers=_cookies("alice"),
        json={
            "campaign_id": campaign,
            "snapshot_id": snapshot,
            "chosen": BASE_CONFIG["factors"][0]["name"],
            "reward": 0.8,
            "turnover": 0.1,
            "idempotency_key": "example-key",
        },
    )
    assert result.status_code == 200, result.text
    config = db.execute(
        "SELECT resolved_config FROM research_trial WHERE trial_id=%s", (result.json()["trial_id"],)
    ).fetchone()[0]
    assert config["selection"]["weighting"] == "bandit"
    assert config["factors"][0]["weight"] > BASE_CONFIG["factors"][0]["weight"]


def test_risk_version_roundtrip(client, db, tmp_path, monkeypatch):
    import numpy as np
    import pandas as pd

    from quant.risk.model import STYLES
    from quant.risk.store import load, save
    from scripts.estimate_risk import fit

    for table in ("risk_model_version", "risk_model_artifact"):
        db.execute(f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING ALL)")
    rng = np.random.default_rng(7)
    panel = pd.DataFrame(rng.normal(size=(90, 10)), columns=list(STYLES))
    panel["industry"] = ["A", "B"] * 45
    panel["float_cap"] = np.exp(panel["size"])
    panel["symbol"] = [str(i) for i in range(30)] * 3
    panel["trade_date"] = pd.date_range("2026-01-05", periods=3).repeat(30)
    panel["visible_date"] = panel["trade_date"] - pd.Timedelta(days=1)
    panel["return"] = rng.normal(size=90) / 100
    day = date(2026, 1, 7)
    model = fit(panel, day)
    version = save(db, tmp_path, model, day, "test", "test", "alice")
    assert load(db, tmp_path, version, day).digest() == model.digest()
    with pytest.raises(ValueError, match="尚不可见"):
        load(db, tmp_path, version, day - timedelta(days=1))
    result = client.get("/api/lab/risk-model", headers=_cookies("alice"))
    assert result.json()["versions"][0]["status"] == "degraded"
    from quant.pipeline.backend import DefaultBackend

    monkeypatch.setattr(
        "quant.api.routers.lab.get_settings",
        lambda: SimpleNamespace(data_dir=tmp_path, research_ai_enabled=True),
    )
    db.execute(
        "INSERT INTO trade_calendar(cal_date,is_open) VALUES "
        "('2026-01-07',true),('2026-01-08',true),('2026-01-09',true) ON CONFLICT DO NOTHING"
    )
    sid = _seed_strategy(db, "归因测试", 101)
    db.execute(
        "INSERT INTO strategy_signal(trade_date,strategy_id,symbol,weight) VALUES "
        "('2026-01-07',%s,'0',1),('2026-01-08',%s,'1',1)",
        (sid, sid),
    )
    bars = panel[["symbol"]].copy()
    bars["trade_date"] = pd.date_range(day, periods=3).repeat(30)
    bars["close"] = np.repeat([100.0, 110.0, 99.0], 30)
    monkeypatch.setattr(DefaultBackend, "price_bars", lambda *args: bars)
    url = f"/api/lab/risk-model/{version}/attribution?strategy_id={sid}&day=2026-01-08"
    single = client.get(url, headers=_cookies("alice"))
    assert single.status_code == 200, single.text
    assert single.json()["specific_volatility_ratio"] is None
    url += "&end=2026-01-09"
    assert client.get(url, headers=_cookies("bob")).is_error
    report = client.get(url, headers=_cookies("alice")).json()
    assert len(report["daily"]) == 2
    parts = report["contributions"]
    assert parts["total"] == pytest.approx(-0.01)
    assert sum(parts[k] for k in ("style_and_country", "industry", "specific")) == pytest.approx(
        parts["total"]
    )
    assert report["specific_volatility_ratio"] < 0.3
    db.execute("DELETE FROM strategy_signal WHERE trade_date='2026-01-08'")
    assert client.get(url, headers=_cookies("alice")).is_error
    next((tmp_path / "risk").glob("*.json")).write_text("{}")
    with pytest.raises(ValueError, match="哈希"):
        load(db, tmp_path, version, day)


def test_autotune_freezes_and_waits(client: TestClient, db: psycopg.Connection) -> None:
    pytest.importorskip("optuna")
    from pathlib import Path

    from quant.research_ai.autotune import search_monitor
    from quant.research_ai.orchestrator import diagnostics

    db.execute(
        Path("scripts/migrate_research_search.sql")
        .read_text()
        .replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE")
        .replace(" REFERENCES research_campaign(campaign_id)", "")
    )
    strategy = _seed_strategy(db, "策略-alice", ALICE["user_id"])
    campaign = _create_campaign(client).json()["campaign_id"]
    assert _start(client, campaign).status_code == 200
    body = {
        "campaign_id": campaign,
        "snapshot_id": _seed_snapshot(db, campaign, strategy),
        "space": {"selection.top_n": {"kind": "int", "low": TOP_N + 1, "high": TOP_N + 3}},
        "limit": 2,
    }
    url = "/api/lab/autotune/search"
    first = client.post(url, json=body, headers=_cookies("alice"))
    assert first.status_code == 200, first.text
    assert len(first.json()["proposals"]) == 1
    repeat = client.post(url, json=body, headers=_cookies("alice"))
    assert repeat.json()["state"] == "waiting_or_unscored"
    assert repeat.json()["proposals"] == first.json()["proposals"]
    changed = client.post(url, json={**body, "seed": 5}, headers=_cookies("alice"))
    assert changed.json()["detail"]["code"] == "SEARCH_SPACE_FROZEN"
    current = first.json()
    for count in (1, 2):
        trial = current["proposals"][-1]["trial_id"]
        monitor = search_monitor(
            db, {"action_type": "patch_config", "campaign_id": campaign, "trial_id": trial}
        )
        assert monitor is not None
        for step in range(1, 61):
            monitor.observe(step, 100 + step)
        assert len(monitor.path) == 3
        db.execute("UPDATE research_trial SET status='scored' WHERE trial_id=%s", (trial,))
        db.execute(
            "INSERT INTO research_metric(trial_id,window_name,metrics,psr) "
            "VALUES (%s,'research',%s,0.6)",
            (
                trial,
                Jsonb(
                    {
                        "n_trades": 5,
                        "total_return": 0.2,
                        "max_drawdown": -0.1,
                        "sharpe_ratio": 1,
                        "search_path": monitor.path,
                    }
                ),
            ),
        )
        assert diagnostics(db, campaign)["n_trial"] == count
        assert (
            db.execute(
                "SELECT usage FROM research_campaign WHERE campaign_id=%s", (campaign,)
            ).fetchone()[0]["trials"]
            == count
        )
        current = client.post(url, json=body, headers=_cookies("alice")).json()
    assert current["state"] == "stopped"
    assert current["proposals"][0]["score"] == pytest.approx(0.2)
    assert len(current["proposals"]) == 2


def test_actions_flow_noop_and_error_codes(client: TestClient, db: psycopg.Connection) -> None:
    strategy_id = _seed_strategy(db, "策略-alice", ALICE["user_id"])
    campaign = _create_campaign(client).json()
    campaign_id = campaign["campaign_id"]

    not_running = client.post(
        f"/api/lab/campaigns/{campaign_id}/actions",
        json=_action_body("patch_config", {"ops": []}),
        headers=_cookies("alice"),
    )
    assert not_running.status_code == 409
    assert not_running.json()["detail"]["code"] == "CAMPAIGN_NOT_RUNNING"

    assert _start(client, campaign_id).status_code == 200
    _seed_snapshot(db, campaign_id, strategy_id, tag="actions")

    unknown = client.post(
        f"/api/lab/campaigns/{campaign_id}/actions",
        json=_action_body("launch_rocket", {}),
        headers=_cookies("alice"),
    )
    assert unknown.status_code == 422

    invalid = client.post(
        f"/api/lab/campaigns/{campaign_id}/actions",
        json=_action_body("patch_config", {"ops": []}),
        headers=_cookies("alice"),
    )
    assert invalid.status_code == 422
    assert invalid.json()["detail"]["code"] == "INVALID_VALUE"

    noop = client.post(
        f"/api/lab/campaigns/{campaign_id}/actions",
        json=_action_body(
            "patch_config", {"ops": [{"op": "set", "path": "selection.top_n", "value": TOP_N}]}
        ),
        headers=_cookies("alice"),
    )
    assert noop.status_code == 200, noop.text
    assert noop.json()["status"] == "skipped"
    assert noop.json()["code"] == "NOOP_PATCH"

    body = _action_body(
        "patch_config", {"ops": [{"op": "set", "path": "selection.top_n", "value": TOP_N + 1}]}
    )
    created = client.post(
        f"/api/lab/campaigns/{campaign_id}/actions", json=body, headers=_cookies("alice")
    )
    assert created.status_code == 200, created.text
    result = created.json()
    assert result["status"] == "created"
    assert result["trial_id"] is not None
    assert result["compiled"]["status"] == "compiled"
    assert result["usage"]["trials"] == 1
    trial_id = result["trial_id"]

    repeated = client.post(
        f"/api/lab/campaigns/{campaign_id}/actions", json=body, headers=_cookies("alice")
    )
    assert repeated.status_code == 200
    assert repeated.json()["status"] == "idempotent"
    assert repeated.json()["trial_id"] == trial_id
    assert repeated.json()["usage"]["trials"] == 1

    control = client.post(
        f"/api/lab/campaigns/{campaign_id}/actions",
        json=_action_body("request_diagnostics", {"trial_id": trial_id}),
        headers=_cookies("alice"),
    )
    assert control.status_code == 200, control.text
    assert control.json()["status"] == "created"
    assert control.json()["trial_id"] is None

    trials = client.get(f"/api/lab/trials?campaign_id={campaign_id}", headers=_cookies("alice"))
    assert trials.status_code == 200
    listing = trials.json()
    assert listing["total"] == 1
    assert listing["items"][0]["status"] == "received"
    assert listing["items"][0]["indeterminate"] is True

    detail = client.get(f"/api/lab/trials/{trial_id}", headers=_cookies("alice"))
    assert detail.status_code == 200
    assert detail.json()["metrics"] == []
    assert detail.json()["resolved_config_hash"]

    diagnostics = client.get(f"/api/lab/trials/{trial_id}/diagnostics", headers=_cookies("alice"))
    assert diagnostics.status_code == 200
    summary = diagnostics.json()["campaign_diagnostics"]
    assert summary["n_trial"] == 1
    assert summary["by_status"] == {"received": 1}

    missing = client.get("/api/lab/trials/999999", headers=_cookies("alice"))
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "TRIAL_NOT_FOUND"

    bad_status = client.get("/api/lab/trials?status=unknown", headers=_cookies("alice"))
    assert bad_status.status_code == 422
    assert bad_status.json()["detail"]["code"] == "INVALID_VALUE"

    stopped = client.post(f"/api/lab/campaigns/{campaign_id}/stop", headers=_cookies("alice"))
    assert stopped.status_code == 200
    rejected = client.post(
        f"/api/lab/campaigns/{campaign_id}/actions",
        json=_action_body("stop", {"conclusion": "结束"}),
        headers=_cookies("alice"),
    )
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "CAMPAIGN_NOT_RUNNING"


def _seed_trial(
    db: psycopg.Connection,
    campaign_id: int,
    generation_id: int,
    snapshot_id: int,
    spec: str,
    status: str = "scored",
) -> int:
    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_trial
              (campaign_id, generation_id, snapshot_id, action_type, spec_hash,
               resolved_config, resolved_config_hash, config_schema_version, status)
            VALUES (%s, %s, %s, 'patch_config', %s, %s, %s, 1, %s)
            RETURNING trial_id
            """,
            (
                campaign_id,
                generation_id,
                snapshot_id,
                spec,
                Jsonb(BASE_CONFIG),
                f"h-{spec}",
                status,
            ),
        )
        return int(cur.fetchone()[0])


def _seed_metric(
    db: psycopg.Connection,
    trial_id: int,
    *,
    metrics: dict[str, Any],
    verdict: str = "ok",
    psr: float | None = None,
    dsr: float | None = None,
) -> None:
    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_metric
              (trial_id, window_name, metrics, sample_n, coverage, psr, dsr, verdict)
            VALUES (%s, 'research', %s, %s, 0.95, %s, %s, %s)
            """,
            (trial_id, Jsonb(metrics), metrics.get("n"), psr, dsr, verdict),
        )


def test_report_exposes_counts_and_indeterminate(
    client: TestClient, db: psycopg.Connection
) -> None:
    strategy_id = _seed_strategy(db, "策略-alice", ALICE["user_id"])
    campaign = _create_campaign(client).json()
    campaign_id = campaign["campaign_id"]
    started = _start(client, campaign_id).json()
    generation_id = started["current_generation"]["generation_id"]
    snapshot_id = _seed_snapshot(db, campaign_id, strategy_id, tag="report")

    good = _seed_trial(db, campaign_id, generation_id, snapshot_id, "spec-good")
    _seed_metric(db, good, metrics={"sharpe": 1.2, "n": 80}, psr=0.97, dsr=0.6)
    weak = _seed_trial(db, campaign_id, generation_id, snapshot_id, "spec-weak")
    _seed_metric(
        db,
        weak,
        metrics={"sharpe": 0.2},
        verdict="insufficient",
        psr=None,
        dsr=None,
    )
    with db.cursor() as cur:
        cur.execute(
            "UPDATE research_generation SET status = 'converged', n_trial = 2, n_eff = NULL, "
            "pbo = 0.42, closed_at = now() WHERE generation_id = %s",
            (generation_id,),
        )

    report = client.get(f"/api/lab/campaigns/{campaign_id}/report", headers=_cookies("alice"))
    assert report.status_code == 200, report.text
    payload = report.json()
    generation = payload["generation"]
    assert generation["status"] == "converged"
    assert generation["n_trial"] == 2
    assert generation["n_eff"] is None
    assert generation["n_eff_indeterminate"] is True
    assert generation["pbo"] == 0.42
    assert generation["determinate"] is False
    assert generation["ranking_error"] is None

    by_trial = {item["trial_id"]: item for item in payload["candidates"]}
    # 代末统一重排会重算 DSR，候选的 rank 与 indeterminate 以重排结果为准
    assert by_trial[good]["dsr"] is not None
    assert by_trial[good]["rank"] == 1
    assert by_trial[good]["indeterminate"] is False
    assert by_trial[weak]["dsr"] is None
    assert by_trial[weak]["indeterminate"] is True
    assert by_trial[weak]["defaulted_fields"] == []

    with db.cursor() as cur:
        cur.execute(
            "UPDATE research_generation SET n_eff = 1.5 WHERE generation_id = %s",
            (generation_id,),
        )
    determinate = client.get(
        f"/api/lab/campaigns/{campaign_id}/report", headers=_cookies("alice")
    ).json()["generation"]
    assert determinate["n_eff"] == 1.5
    assert determinate["n_eff_indeterminate"] is False

    missing = client.get(
        f"/api/lab/campaigns/{campaign_id}/report?generation_id=999999",
        headers=_cookies("alice"),
    )
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "TRIAL_NOT_FOUND"


def test_campaign_diagnostics_artifact_and_defaulted_fields(
    client: TestClient,
    db: psycopg.Connection,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    strategy_id = _seed_strategy(db, "策略-alice", ALICE["user_id"])
    campaign = _create_campaign(client).json()
    campaign_id = campaign["campaign_id"]
    started = _start(client, campaign_id).json()
    generation_id = started["current_generation"]["generation_id"]
    snapshot_id = _seed_snapshot(db, campaign_id, strategy_id, tag="diagnostics")

    failed = _seed_trial(
        db, campaign_id, generation_id, snapshot_id, "spec-failed", status="failed"
    )
    with db.cursor() as cur:
        cur.execute(
            "UPDATE research_trial SET error_code = 'DATA_INSUFFICIENT', "
            "error_detail = '无 bar 数据', defaulted_fields = ARRAY['selection.top_n'] "
            "WHERE trial_id = %s",
            (failed,),
        )

    report = client.get(f"/api/lab/campaigns/{campaign_id}/report", headers=_cookies("alice"))
    candidate = report.json()["candidates"][0]
    assert candidate["defaulted_fields"] == ["selection.top_n"]
    assert candidate["error_code"] == "DATA_INSUFFICIENT"
    assert candidate["error_detail"] == "无 bar 数据"

    diagnostics = client.get(
        f"/api/lab/campaigns/{campaign_id}/diagnostics?generation_id={generation_id}",
        headers=_cookies("alice"),
    )
    assert diagnostics.status_code == 200, diagnostics.text
    summary = diagnostics.json()
    assert summary["n_trial"] == 1
    assert summary["by_status"] == {"failed": 1}
    assert summary["failures"][0]["error_code"] == "DATA_INSUFFICIENT"
    assert summary["failures"][0]["count"] == 1
    assert summary["defaulted_fields"] == {"selection.top_n": 1}
    assert summary["data_unavailable"]["trial_ids"] == [failed]

    bob = client.get(f"/api/lab/campaigns/{campaign_id}/diagnostics", headers=_cookies("bob"))
    assert bob.status_code == 403

    path = tmp_path / "research" / "trials" / f"trial_{failed}" / "result.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"nav": [{"date": "2026-01-05", "value": 1.0}]}', encoding="utf-8")
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO research_artifact "
            "(trial_id, kind, uri, schema_version, row_count, content_hash, bytes) "
            "VALUES (%s, 'trial_result', %s, '1', 1, 'hash', 16) RETURNING artifact_id",
            (failed, str(path)),
        )
        artifact_id = int(cur.fetchone()[0])

    downloaded = client.get(
        f"/api/lab/trials/{failed}/artifacts/{artifact_id}", headers=_cookies("alice")
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.json()["nav"][0]["value"] == 1.0
    assert "attachment" in downloaded.headers.get("content-disposition", "")

    other = _seed_trial(db, campaign_id, generation_id, snapshot_id, "spec-other")
    wrong_trial = client.get(
        f"/api/lab/trials/{other}/artifacts/{artifact_id}", headers=_cookies("alice")
    )
    assert wrong_trial.status_code == 404
    assert wrong_trial.json()["detail"]["code"] == "ARTIFACT_NOT_FOUND"

    outside = tmp_path.parent / "outside_result.json"
    outside.write_text("{}", encoding="utf-8")
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO research_artifact "
            "(trial_id, kind, uri, schema_version, row_count, content_hash, bytes) "
            "VALUES (%s, 'trial_result', %s, '1', 0, 'hash2', 2) RETURNING artifact_id",
            (other, str(outside)),
        )
        outside_id = int(cur.fetchone()[0])
    blocked = client.get(
        f"/api/lab/trials/{other}/artifacts/{outside_id}", headers=_cookies("alice")
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "ARTIFACT_MISSING"


def test_backfill_endpoint_progress_and_coverage(
    client: TestClient, db: psycopg.Connection
) -> None:
    today = date.today()
    days = [today - timedelta(days=2), today - timedelta(days=1), today]
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO factor_version (factor_name, version, source, spec, dsl_hash, status, "
            "created_by) VALUES ('mom_20', 1, 'manual', %s, 'hash-v1', 'active', 'tester')",
            (Jsonb({"name": "mom_20", "category": "tech", "func_name": "mom_20"}),),
        )
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(day,) for day in days],
        )

    body = {"version": 1, "date_from": days[0].isoformat(), "date_to": days[-1].isoformat()}
    started = client.post("/api/lab/factors/mom_20/backfill", json=body, headers=_cookies("alice"))
    assert started.status_code == 200, started.text
    payload = started.json()
    job = payload["job"]
    assert job["status"] == "queued"
    assert job["progress_total"] == 3
    assert job["task_id"] is not None
    assert payload["coverage"]["expected_days"] == 3
    assert payload["coverage"]["available_days"] == 0
    assert len(payload["coverage"]["missing_dates"]) == 3
    path = f"/api/lab/factors/mom_20/backfill/{job['job_id']}"
    assert client.post(f"{path}/pause", headers=_cookies("bob")).status_code == 404
    assert client.post(f"{path}/pause", headers=_cookies("alice")).json()["status"] == "paused"
    assert client.post(f"{path}/resume", headers=_cookies("alice")).json()["status"] == "queued"

    running = client.post("/api/lab/factors/mom_20/backfill", json=body, headers=_cookies("alice"))
    assert running.status_code == 409
    assert running.json()["detail"]["code"] == "BACKFILL_RUNNING"

    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO factor_value_manifest "
            "(factor_name, version, trade_date, uri, row_count, output_hash, status) "
            "VALUES ('mom_20', 1, %s, 'factor_values/mom_20/v1/2026/x.parquet', 10, 'h1', 'ready')",
            (days[0],),
        )

    listed = client.get("/api/lab/factors/mom_20/backfill", headers=_cookies("alice"))
    assert listed.status_code == 200
    listed_payload = listed.json()
    assert len(listed_payload["jobs"]) == 1
    assert listed_payload["coverage"]["available_days"] == 1
    assert listed_payload["coverage"]["coverage"] == pytest.approx(1 / 3, abs=1e-6)

    one_job = client.get(
        f"/api/lab/factors/mom_20/backfill?job_id={job['job_id']}", headers=_cookies("alice")
    )
    assert one_job.status_code == 200
    assert one_job.json()["jobs"][0]["job_id"] == job["job_id"]

    coverage = client.get(
        "/api/lab/factors/mom_20/coverage"
        f"?version=1&date_from={days[0].isoformat()}&date_to={days[-1].isoformat()}",
        headers=_cookies("alice"),
    )
    assert coverage.status_code == 200
    assert coverage.json()["available_days"] == 1

    future = (today + timedelta(days=1)).isoformat()
    outside = client.post(
        "/api/lab/factors/mom_20/backfill",
        json={"version": 1, "date_from": today.isoformat(), "date_to": future},
        headers=_cookies("alice"),
    )
    assert outside.status_code == 422
    assert outside.json()["detail"]["code"] == "FACTOR_VALUE_INVALID"

    missing_job = client.get(
        "/api/lab/factors/mom_20/backfill?job_id=999999", headers=_cookies("alice")
    )
    assert missing_job.status_code == 404
    assert missing_job.json()["detail"]["code"] == "BACKFILL_NOT_FOUND"


def test_disabled_switch_returns_503_without_side_effects(
    client: TestClient, db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_strategy(db, "策略-alice", ALICE["user_id"])
    monkeypatch.setenv("QUANT_RESEARCH_AI_ENABLED", "false")
    get_settings.cache_clear()

    listing = client.get("/api/lab/campaigns", headers=_cookies("alice"))
    assert listing.status_code == 503
    assert listing.json()["detail"]["code"] == "RESEARCH_DISABLED"

    created = _create_campaign(client)
    assert created.status_code == 503
    assert created.json()["detail"]["code"] == "RESEARCH_DISABLED"

    usage = client.get("/api/lab/usage", headers=_cookies("alice"))
    assert usage.status_code == 503

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM research_campaign")
        assert int(cur.fetchone()[0]) == 0
        cur.execute("SELECT count(*) FROM research_action")
        assert int(cur.fetchone()[0]) == 0


def test_publish_list_reads_registered_ai_factor_by_name(client, db):
    db.execute("CREATE TEMP TABLE publish_record (LIKE public.publish_record INCLUDING ALL)")
    db.execute("CREATE TEMP TABLE factor_registry(name text, source_type text)")
    db.execute("INSERT INTO factor_registry VALUES ('example_factor', 'ai')")
    response = client.get("/api/lab/publish", headers=_cookies("alice"))
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 0
