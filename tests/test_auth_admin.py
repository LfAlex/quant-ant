"""鉴权与管理面回归：密码、会话、中间件拦截、角色/菜单与审计。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quant.api.app import _register_auth_middleware
from quant.api.auth import PgAuthStore, hash_password, verify_password
from quant.core.config import get_settings

SCHEMA = "auth_admin_test"
TABLES = (
    "app_user",
    "app_role",
    "app_menu",
    "app_role_menu",
    "app_session",
    "app_audit_log",
    "user_preference",
    # bootstrap 的存量认领会触达这些个人数据表
    "strategy_config",
    "watchlist_group",
    "research_note",
    "social_watch",
    "llm_feedback",
    "kline_training_career_account",
    "kline_training_career_settlement",
    "kline_training_session",
)
SUPER_PASSWORD = "superpass2026"
USER_PASSWORD = "userpass2026"


def _connect() -> psycopg.Connection:
    conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    with conn.cursor() as cur:
        cur.execute(f"SET search_path TO {SCHEMA}")
    return conn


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
            cur.execute(f"SET search_path TO {SCHEMA}")
            cur.execute(
                "INSERT INTO app_role (code, name, description, is_super, is_system) VALUES "
                "('super_admin', '超级管理员', '', true, true), "
                "('default', '普通用户', '', false, true)"
            )
            cur.execute(
                "INSERT INTO app_menu "
                "(code, path, label, group_code, group_label, group_sort, sort, admin_only) "
                "VALUES "
                "('overview.brief', '/brief', '每日简报', 'overview', '总览', 10, 10, false), "
                "('tasks.tasks', '/tasks', '执行中心', 'tasks', '任务管理', 50, 20, false), "
                "('tasks.workbench', '/workbench', '任务配置', 'tasks', '任务管理', "
                "50, 10, false), "
                "('admin.users', '/admin/users', '用户管理', 'admin', '系统管理', 60, 10, true)"
            )
            cur.execute(
                "INSERT INTO app_role_menu (role_id, menu_id) "
                "SELECT r.role_id, m.menu_id FROM app_role r, app_menu m "
                "WHERE r.code = 'default' AND m.code IN ('overview.brief', 'tasks.tasks')"
            )
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture
def store(pg: psycopg.Connection) -> PgAuthStore:
    with pg.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
        cur.execute(f"SET search_path TO {SCHEMA}")
        cur.execute(
            "INSERT INTO app_role (code, name, description, is_super, is_system) VALUES "
            "('super_admin', '超级管理员', '', true, true), "
            "('default', '普通用户', '', false, true)"
        )
        cur.execute(
            "INSERT INTO app_menu "
            "(code, path, label, group_code, group_label, group_sort, sort, admin_only) "
            "VALUES "
            "('overview.brief', '/brief', '每日简报', 'overview', '总览', 10, 10, false), "
            "('tasks.tasks', '/tasks', '执行中心', 'tasks', '任务管理', 50, 20, false), "
            "('tasks.workbench', '/workbench', '任务配置', 'tasks', '任务管理', 50, 10, false), "
            "('admin.users', '/admin/users', '用户管理', 'admin', '系统管理', 60, 10, true)"
        )
        cur.execute(
            "INSERT INTO app_role_menu (role_id, menu_id) "
            "SELECT r.role_id, m.menu_id FROM app_role r, app_menu m "
            "WHERE r.code = 'default' AND m.code IN ('overview.brief', 'tasks.tasks')"
        )
    return PgAuthStore(connect_fn=_connect)


@pytest.fixture
def client(store: PgAuthStore) -> TestClient:
    from quant.api.routers.admin import router as admin_router
    from quant.api.routers.auth import router as auth_router

    app = FastAPI()
    app.state.auth_store = store
    app.include_router(auth_router, prefix="/api")
    app.include_router(admin_router)

    @app.get("/api/tasks")
    def _tasks() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/brief")
    def _brief() -> dict[str, bool]:
        return {"ok": True}

    _register_auth_middleware(app, store, True)
    return TestClient(app)


def _make_super(store: PgAuthStore, username: str = "boss") -> dict:
    role = store.role_by_code("super_admin")
    assert role is not None
    return store.create_user(username, "超管", hash_password(SUPER_PASSWORD), int(role["role_id"]))


def _make_default(store: PgAuthStore, username: str = "alice") -> dict:
    role = store.role_by_code("default")
    assert role is not None
    return store.create_user(username, "普通", hash_password(USER_PASSWORD), int(role["role_id"]))


def _login(client: TestClient, username: str, password: str):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def _menu_id(store: PgAuthStore, code: str) -> int:
    return int(next(row["menu_id"] for row in store.list_menus() if row["code"] == code))


def test_password_hash_roundtrip() -> None:
    stored = hash_password("abcdefgh")
    assert verify_password("abcdefgh", stored)
    assert not verify_password("abcdefgi", stored)
    assert not verify_password("abcdefgh", "bcrypt$broken")
    with pytest.raises(ValueError):
        hash_password("short")


def test_bootstrap_only_once_and_login(client: TestClient, store: PgAuthStore) -> None:
    assert client.get("/api/auth/status").json() == {"initialized": False}
    first = client.post(
        "/api/auth/bootstrap",
        json={"username": "root", "password": SUPER_PASSWORD, "display_name": "根"},
    )
    assert first.status_code == 200
    body = first.json()
    assert body["user"]["is_super"] is True
    assert {menu["code"] for menu in body["menus"]} == {
        "overview.brief",
        "tasks.tasks",
        "tasks.workbench",
        "admin.users",
    }
    again = client.post(
        "/api/auth/bootstrap",
        json={"username": "root2", "password": SUPER_PASSWORD},
    )
    assert again.status_code == 403

    client.post("/api/auth/logout")
    assert client.get("/api/auth/me").status_code == 401
    wrong = _login(client, "root", "wrong-password")
    assert wrong.status_code == 401
    ok = _login(client, "root", SUPER_PASSWORD)
    assert ok.status_code == 200
    assert client.get("/api/auth/me").json()["user"]["username"] == "root"
    assert store.list_audit()[0]["action"] == "auth.bootstrap"


def test_auth_gate_and_menu_api_prefix(client: TestClient, store: PgAuthStore) -> None:
    _make_super(store)
    _make_default(store)
    assert client.get("/api/brief").status_code == 401

    assert _login(client, "alice", USER_PASSWORD).status_code == 200
    assert client.get("/api/brief").status_code == 200
    assert client.get("/api/tasks").status_code == 200
    assert client.get("/api/admin/users").status_code == 403
    client.post("/api/auth/logout")

    store.set_role_menus(
        int(store.role_by_code("default")["role_id"]),
        [_menu_id(store, "overview.brief")],  # 只剩 brief，不含 tasks.tasks
    )
    assert _login(client, "alice", USER_PASSWORD).status_code == 200
    assert client.get("/api/tasks").status_code == 403
    assert client.get("/api/brief").status_code == 200
    client.post("/api/auth/logout")

    assert _login(client, "boss", SUPER_PASSWORD).status_code == 200
    assert client.get("/api/tasks").status_code == 200


def test_must_change_password_blocks_business_api(client: TestClient, store: PgAuthStore) -> None:
    user = _make_super(store, "resetme")
    store.set_password(int(user["user_id"]), hash_password("initial2026"), must_change=True)
    assert _login(client, "resetme", "initial2026").status_code == 200
    blocked = client.get("/api/brief")
    assert blocked.status_code == 403
    assert "修改初始密码" in blocked.json()["detail"]
    assert client.get("/api/auth/me").status_code == 200
    changed = client.put(
        "/api/auth/password",
        json={"current_password": "initial2026", "new_password": "changed2026"},
    )
    assert changed.status_code == 200
    assert client.get("/api/brief").status_code == 200


def test_admin_users_roles_menus_and_audit(client: TestClient, store: PgAuthStore) -> None:
    _make_super(store)
    assert _login(client, "boss", SUPER_PASSWORD).status_code == 200

    created = client.post(
        "/api/admin/users",
        json={"username": "bob", "password": USER_PASSWORD, "role_code": "default"},
    )
    assert created.status_code == 201
    assert created.json()["role_code"] == "default"
    assert (
        client.post(
            "/api/admin/users",
            json={"username": "bob", "password": USER_PASSWORD, "role_code": "default"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/admin/users",
            json={"username": "carol", "password": USER_PASSWORD, "role_code": "missing"},
        ).status_code
        == 422
    )

    users = client.get("/api/admin/users").json()
    assert [row["username"] for row in users] == ["boss", "bob"]
    menus = client.get("/api/admin/menus").json()
    menu_ids = {row["code"]: row["menu_id"] for row in menus}
    roles = {row["code"]: row for row in client.get("/api/admin/roles").json()}
    assert roles["super_admin"]["user_count"] == 1
    assert roles["default"]["user_count"] == 1
    assert sorted(roles["default"]["menu_ids"]) == sorted(
        [menu_ids["overview.brief"], menu_ids["tasks.tasks"]]
    )

    default_role_id = roles["default"]["role_id"]
    admin_only_menu = menu_ids["admin.users"]
    forbidden = client.put(
        f"/api/admin/roles/{default_role_id}/menus",
        json={"menu_ids": [menu_ids["overview.brief"], admin_only_menu]},
    )
    assert forbidden.status_code == 422
    assert (
        client.put(
            f"/api/admin/roles/{roles['super_admin']['role_id']}/menus",
            json={"menu_ids": [menu_ids["overview.brief"]]},
        ).status_code
        == 409
    )
    assert client.delete(f"/api/admin/roles/{default_role_id}").status_code == 409

    patched = client.patch(
        f"/api/admin/menus/{menu_ids['overview.brief']}",
        json={"visible": False},
    )
    assert patched.status_code == 200
    assert patched.json()["visible"] is False

    upgraded = client.patch(
        f"/api/admin/users/{users[0]['user_id']}",
        json={"is_active": False},
    )
    assert upgraded.status_code == 409  # 唯一启用的超管不可停用
    actions = [row["action"] for row in client.get("/api/admin/audit").json()]
    assert "admin.user_create" in actions
    assert "admin.menu_update" in actions


def test_role_menus_and_session_lifecycle(
    client: TestClient,
    store: PgAuthStore,
) -> None:
    super_user = _make_super(store)
    _make_default(store)
    login = _login(client, "alice", USER_PASSWORD)
    assert login.status_code == 200
    assert {menu["code"] for menu in login.json()["menus"]} == {
        "overview.brief",
        "tasks.tasks",
    }
    prefs = client.put(
        "/api/me/preferences",
        json={"settings": {"ma_windows": [5, 40, 160]}},
    )
    assert prefs.status_code == 200
    assert client.get("/api/me/preferences").json()["settings"] == {
        "ma_windows": [5, 40, 160],
    }
    client.post("/api/auth/logout")
    assert client.get("/api/brief").status_code == 401

    store.set_password(int(super_user["user_id"]), hash_password("again2026"), must_change=False)
    assert _login(client, "boss", "again2026").status_code == 200
    store.update_user(int(super_user["user_id"]), {"is_active": False})
    assert client.get("/api/brief").status_code == 401


def test_claim_legacy_data_moves_local_training(
    store: PgAuthStore,
    pg: psycopg.Connection,
) -> None:
    admin = _make_super(store)
    owner = str(admin["user_id"])
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO kline_training_career_account "
            "(owner_key, balance, cycle_no, loss_count, bankruptcy_count, windfall_count, "
            " created_at, updated_at) "
            "VALUES ('local', 100000, 1, 0, 0, 0, now(), now())"
        )
        cur.execute(
            "INSERT INTO kline_training_career_settlement "
            "(session_id, owner_key, cycle_no, training_return_pct, balance_before, "
            " settled_balance, balance_after, settled_at) "
            "VALUES ('00000000-0000-0000-0000-000000000001', 'local', 1, 1.5, 100000, "
            " 101500, 101500, now())"
        )
        cur.execute(
            "INSERT INTO kline_training_session "
            "(session_id, status, owner_key, snapshot, config, current_index, revision, cash, "
            " quantity, closed_round_trips, equity_curve) "
            "VALUES ('00000000-0000-0000-0000-000000000001', 'finished', 'local', "
            " '{}'::jsonb, '{}'::jsonb, 0, 0, 0, 0, '[]'::jsonb, '[]'::jsonb)"
        )
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status, owner_id) "
            "VALUES ('legacy', 1, '{}'::jsonb, '{}'::jsonb, 'active', NULL)"
        )

    counts = store.claim_legacy_data(int(admin["user_id"]))
    assert counts["strategy_config"] == 1
    assert counts["kline_training_career_account"] == 1
    assert counts["kline_training_career_settlement"] == 1
    assert counts["kline_training_session"] == 1
    with pg.cursor() as cur:
        cur.execute("SELECT owner_key FROM kline_training_career_account")
        assert [row[0] for row in cur.fetchall()] == [owner]
        cur.execute("SELECT owner_key FROM kline_training_career_settlement")
        assert [row[0] for row in cur.fetchall()] == [owner]
        cur.execute("SELECT owner_key FROM kline_training_session")
        assert [row[0] for row in cur.fetchall()] == [owner]
        cur.execute("SELECT owner_id FROM strategy_config WHERE name = 'legacy'")
        assert cur.fetchone()[0] == int(admin["user_id"])
