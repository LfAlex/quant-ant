"""登录会话与 RBAC：密码哈希、会话 Cookie、菜单权限查询、用户/角色/菜单存储。

设计约束：
- 仅本地单机部署，使用 HttpOnly + SameSite=Lax 的会话 Cookie，不引入 JWT。
- 密码用标准库 hashlib.scrypt（格式 scrypt$n$r$p$salt$hash），会话令牌只存 sha256。
- 菜单权限挂在角色上；admin_only 菜单永远不可授予非超管角色。
- 定时任务/流水线以系统身份访问仓储，不依赖请求上下文（SYSTEM_USER）。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, LiteralString, Protocol

from fastapi import Depends, HTTPException, Request
from psycopg.rows import dict_row

from quant.core.db import get_conn, require_row
from quant.core.logger import logger

SESSION_COOKIE = "quant_session"
SESSION_TTL = timedelta(days=7)
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 64
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
MAX_LOGIN_FAILURES = 5
LOGIN_LOCK_SECONDS = 300

SYSTEM_USER: dict[str, Any] = {
    "user_id": 0,
    "username": "system",
    "display_name": "系统",
    "role_id": 0,
    "role_code": "super_admin",
    "role_name": "超级管理员",
    "is_super": True,
    "is_active": True,
    "must_change_password": False,
}

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
ROLE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


def hash_password(password: str) -> str:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise ValueError(f"密码长度需在 {MIN_PASSWORD_LENGTH}~{MAX_PASSWORD_LENGTH} 位之间")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(digest_hex) // 2,
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def new_session_token() -> tuple[str, str]:
    """返回 (明文令牌, 入库哈希)；明文只在响应 Cookie 中出现一次。"""
    token = secrets.token_urlsafe(32)
    return token, session_digest(token)


def session_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class LoginThrottle:
    """进程内登录节流：同一账号连续失败 5 次锁 5 分钟。"""

    def __init__(self) -> None:
        self._state: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def blocked(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            failures, until = self._state.get(key, (0, 0.0))
            if until > now:
                return int(until - now) + 1
            return 0

    def fail(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            failures, until = self._state.get(key, (0, 0.0))
            failures = 1 if until and until <= now else failures + 1
            until = now + LOGIN_LOCK_SECONDS if failures >= MAX_LOGIN_FAILURES else 0.0
            self._state[key] = (failures, until)

    def reset(self, key: str) -> None:
        with self._lock:
            self._state.pop(key, None)


login_throttle = LoginThrottle()


class AuthStore(Protocol):
    def count_active_supers(self) -> int: ...
    def find_user(self, username: str) -> dict[str, Any] | None: ...
    def session_user(self, token_hash: str) -> dict[str, Any] | None: ...
    def touch_session(self, token_hash: str) -> None: ...
    def create_session(self, user_id: int, token_hash: str, expires_at: datetime) -> None: ...
    def delete_session(self, token_hash: str) -> None: ...
    def delete_user_sessions(self, user_id: int, keep: str | None = None) -> None: ...
    def update_login(self, user_id: int) -> None: ...
    def set_password(self, user_id: int, password_hash: str, must_change: bool = False) -> None: ...
    def menus_for_user(self, user_id: int, is_super: bool) -> list[dict[str, Any]]: ...
    def menu_codes(self, user_id: int, is_super: bool) -> set[str]: ...
    def get_preferences(self, user_id: int) -> dict[str, Any]: ...
    def save_preferences(self, user_id: int, settings: Mapping[str, Any]) -> dict[str, Any]: ...
    # 管理面
    def list_users(self) -> list[dict[str, Any]]: ...
    def create_user(
        self,
        username: str,
        display_name: str,
        password_hash: str,
        role_id: int,
    ) -> dict[str, Any]: ...
    def update_user(self, user_id: int, fields: Mapping[str, Any]) -> dict[str, Any]: ...
    def get_role(self, role_id: int) -> dict[str, Any]: ...
    def role_by_code(self, code: str) -> dict[str, Any] | None: ...
    def list_roles(self) -> list[dict[str, Any]]: ...
    def create_role(self, code: str, name: str, description: str) -> dict[str, Any]: ...
    def update_role(self, role_id: int, name: str, description: str) -> dict[str, Any]: ...
    def delete_role(self, role_id: int) -> None: ...
    def set_role_menus(self, role_id: int, menu_ids: list[int]) -> None: ...
    def list_menus(self) -> list[dict[str, Any]]: ...
    def update_menu(self, menu_id: int, fields: Mapping[str, Any]) -> dict[str, Any]: ...
    def audit(
        self,
        actor_user_id: int,
        action: str,
        target: str,
        detail: Mapping[str, Any],
    ) -> None: ...
    def list_audit(self, limit: int = 50) -> list[dict[str, Any]]: ...
    def claim_legacy_data(self, admin_user_id: int) -> dict[str, int]: ...


class PgAuthStore:
    def __init__(self, connect_fn: Callable[..., Any] | None = None) -> None:
        self._connect = connect_fn or get_conn

    @contextmanager
    def _cursor(self):
        with self._connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            yield cur

    def find_user(self, username: str) -> dict[str, Any] | None:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT u.user_id, u.username, u.display_name, u.password_hash, u.is_active,
                       u.must_change_password, u.role_id,
                       r.code AS role_code, r.name AS role_name, r.is_super
                FROM app_user u JOIN app_role r USING (role_id)
                WHERE u.username = %s
                """,
                (username,),
            )
            return cur.fetchone()

    def session_user(self, token_hash: str) -> dict[str, Any] | None:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT u.user_id, u.username, u.display_name, u.is_active,
                       u.must_change_password, u.role_id,
                       r.code AS role_code, r.name AS role_name, r.is_super
                FROM app_session s
                JOIN app_user u ON u.user_id = s.user_id
                JOIN app_role r USING (role_id)
                WHERE s.token_hash = %s AND s.expires_at > now()
                """,
                (token_hash,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            if not row["is_active"]:
                cur.execute("DELETE FROM app_session WHERE token_hash = %s", (token_hash,))
                return None
            cur.execute(
                "UPDATE app_session SET last_seen_at = now() WHERE token_hash = %s",
                (token_hash,),
            )
            return row

    def touch_session(self, token_hash: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE app_session SET last_seen_at = now() WHERE token_hash = %s",
                (token_hash,),
            )

    def create_session(self, user_id: int, token_hash: str, expires_at: datetime) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO app_session (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
                (token_hash, user_id, expires_at),
            )

    def delete_session(self, token_hash: str) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM app_session WHERE token_hash = %s", (token_hash,))

    def delete_user_sessions(self, user_id: int, keep: str | None = None) -> None:
        with self._cursor() as cur:
            if keep:
                cur.execute(
                    "DELETE FROM app_session WHERE user_id = %s AND token_hash <> %s",
                    (user_id, keep),
                )
            else:
                cur.execute("DELETE FROM app_session WHERE user_id = %s", (user_id,))

    def update_login(self, user_id: int) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE app_user SET last_login_at = now() WHERE user_id = %s",
                (user_id,),
            )

    def set_password(self, user_id: int, password_hash: str, must_change: bool = False) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE app_user SET password_hash = %s, must_change_password = %s, "
                "updated_at = now() WHERE user_id = %s",
                (password_hash, must_change, user_id),
            )

    def menus_for_user(self, user_id: int, is_super: bool) -> list[dict[str, Any]]:
        with self._cursor() as cur:
            if is_super:
                cur.execute(
                    "SELECT menu_id, code, path, label, group_code, group_label, group_sort, "
                    "sort, admin_only, visible FROM app_menu WHERE visible "
                    "ORDER BY group_sort, sort, menu_id"
                )
            else:
                cur.execute(
                    """
                    SELECT m.menu_id, m.code, m.path, m.label, m.group_code, m.group_label,
                           m.group_sort, m.sort, m.admin_only, m.visible
                    FROM app_menu m
                    JOIN app_role_menu rm USING (menu_id)
                    JOIN app_user u ON u.role_id = rm.role_id
                    WHERE u.user_id = %s AND m.visible
                    ORDER BY m.group_sort, m.sort, m.menu_id
                    """,
                    (user_id,),
                )
            return [dict(row) for row in cur.fetchall()]

    def menu_codes(self, user_id: int, is_super: bool) -> set[str]:
        return {menu["code"] for menu in self.menus_for_user(user_id, is_super)}

    def get_preferences(self, user_id: int) -> dict[str, Any]:
        with self._cursor() as cur:
            cur.execute("SELECT settings FROM user_preference WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            return dict(row["settings"]) if row else {}

    def save_preferences(self, user_id: int, settings: Mapping[str, Any]) -> dict[str, Any]:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_preference (user_id, settings, updated_at)
                VALUES (%s, %s::jsonb, now())
                ON CONFLICT (user_id) DO UPDATE
                   SET settings = EXCLUDED.settings, updated_at = now()
                """,
                (user_id, _json_dumps(settings)),
            )
        return dict(settings)

    def list_users(self) -> list[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT u.user_id, u.username, u.display_name, u.is_active,
                       u.must_change_password, u.last_login_at, u.created_at,
                       u.role_id, r.code AS role_code, r.name AS role_name, r.is_super
                FROM app_user u JOIN app_role r USING (role_id)
                ORDER BY u.user_id
                """
            )
            return [dict(row) for row in cur.fetchall()]

    def create_user(
        self,
        username: str,
        display_name: str,
        password_hash: str,
        role_id: int,
    ) -> dict[str, Any]:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO app_user (username, display_name, password_hash, role_id)
                VALUES (%s, %s, %s, %s) RETURNING user_id
                """,
                (username, display_name, password_hash, role_id),
            )
            user_id = require_row(cur.fetchone())["user_id"]
        return self._user_row(user_id)

    def update_user(self, user_id: int, fields: Mapping[str, Any]) -> dict[str, Any]:
        allowed: tuple[LiteralString, ...] = (
            "display_name",
            "role_id",
            "is_active",
            "must_change_password",
        )
        updates: dict[LiteralString, Any] = {key: fields[key] for key in allowed if key in fields}
        if updates:
            assignments = ", ".join(f"{key} = %s" for key in updates)
            with self._cursor() as cur:
                cur.execute(
                    f"UPDATE app_user SET {assignments}, updated_at = now() WHERE user_id = %s",
                    (*updates.values(), user_id),
                )
        return self._user_row(user_id)

    def _user_row(self, user_id: int) -> dict[str, Any]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT u.user_id, u.username, u.display_name, u.is_active,
                       u.must_change_password, u.last_login_at, u.created_at,
                       u.role_id, r.code AS role_code, r.name AS role_name, r.is_super
                FROM app_user u JOIN app_role r USING (role_id)
                WHERE u.user_id = %s
                """,
                (user_id,),
            )
            row = cur.fetchone()
        if row is None:
            raise KeyError(f"用户不存在：{user_id}")
        return dict(row)

    def get_role(self, role_id: int) -> dict[str, Any]:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM app_role WHERE role_id = %s", (role_id,))
            row = cur.fetchone()
        if row is None:
            raise KeyError(f"角色不存在：{role_id}")
        return dict(row)

    def role_by_code(self, code: str) -> dict[str, Any] | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM app_role WHERE code = %s", (code,))
            row = cur.fetchone()
            return dict(row) if row else None

    def list_roles(self) -> list[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT r.role_id, r.code, r.name, r.is_super, r.is_system, r.description,
                       r.created_at,
                       COALESCE(array_agg(rm.menu_id) FILTER (WHERE rm.menu_id IS NOT NULL), '{}')
                         AS menu_ids,
                       COUNT(DISTINCT u.user_id) AS user_count
                FROM app_role r
                LEFT JOIN app_role_menu rm USING (role_id)
                LEFT JOIN app_user u USING (role_id)
                GROUP BY r.role_id
                ORDER BY r.is_super DESC, r.role_id
                """
            )
            return [dict(row) for row in cur.fetchall()]

    def create_role(self, code: str, name: str, description: str) -> dict[str, Any]:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO app_role (code, name, description) VALUES (%s, %s, %s) "
                "RETURNING role_id",
                (code, name, description),
            )
            role_id = require_row(cur.fetchone())["role_id"]
        return self.get_role(role_id)

    def update_role(self, role_id: int, name: str, description: str) -> dict[str, Any]:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE app_role SET name = %s, description = %s WHERE role_id = %s",
                (name, description, role_id),
            )
        return self.get_role(role_id)

    def delete_role(self, role_id: int) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM app_role WHERE role_id = %s", (role_id,))

    def set_role_menus(self, role_id: int, menu_ids: list[int]) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM app_role_menu WHERE role_id = %s", (role_id,))
            if menu_ids:
                cur.execute(
                    "INSERT INTO app_role_menu (role_id, menu_id) "
                    "SELECT %s, unnest(%s::bigint[]) ON CONFLICT DO NOTHING",
                    (role_id, menu_ids),
                )

    def list_menus(self) -> list[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT menu_id, code, path, label, group_code, group_label, group_sort, "
                "sort, admin_only, visible FROM app_menu ORDER BY group_sort, sort, menu_id"
            )
            return [dict(row) for row in cur.fetchall()]

    def update_menu(self, menu_id: int, fields: Mapping[str, Any]) -> dict[str, Any]:
        allowed: tuple[LiteralString, ...] = ("label", "visible", "sort", "group_sort")
        updates: dict[LiteralString, Any] = {key: fields[key] for key in allowed if key in fields}
        if updates:
            assignments = ", ".join(f"{key} = %s" for key in updates)
            with self._cursor() as cur:
                cur.execute(
                    f"UPDATE app_menu SET {assignments}, updated_at = now() WHERE menu_id = %s",
                    (*updates.values(), menu_id),
                )
        with self._cursor() as cur:
            cur.execute(
                "SELECT menu_id, code, path, label, group_code, group_label, group_sort, "
                "sort, admin_only, visible FROM app_menu WHERE menu_id = %s",
                (menu_id,),
            )
            row = cur.fetchone()
        if row is None:
            raise KeyError(f"菜单不存在：{menu_id}")
        return dict(row)

    def audit(
        self,
        actor_user_id: int,
        action: str,
        target: str,
        detail: Mapping[str, Any],
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO app_audit_log (actor_user_id, action, target, detail) "
                "VALUES (%s, %s, %s, %s::jsonb)",
                (actor_user_id or None, action, target, _json_dumps(detail)),
            )

    def list_audit(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT a.log_id, a.action, a.target, a.detail, a.created_at,
                       u.username AS actor
                FROM app_audit_log a LEFT JOIN app_user u ON u.user_id = a.actor_user_id
                ORDER BY a.log_id DESC LIMIT %s
                """,
                (limit,),
            )
            return [dict(row) for row in cur.fetchall()]

    def count_active_supers(self) -> int:
        with self._cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM app_user u JOIN app_role r USING (role_id) "
                "WHERE r.is_super AND u.is_active"
            )
            return int(require_row(cur.fetchone())["n"])

    def claim_legacy_data(self, admin_user_id: int) -> dict[str, int]:
        """把存量无主个人数据认领给初始超管；训练 owner_key='local' 一并迁移。"""
        counts: dict[str, int] = {}
        owner = str(admin_user_id)
        with self._cursor() as cur:
            for table in (
                "strategy_config",
                "watchlist_group",
                "research_note",
                "social_watch",
                "llm_feedback",
            ):
                cur.execute(
                    f"UPDATE {table} SET owner_id = %s WHERE owner_id IS NULL",
                    (admin_user_id,),
                )
                counts[table] = cur.rowcount
            cur.execute(
                "SELECT count(*) AS n FROM kline_training_career_account WHERE owner_key = %s",
                (owner,),
            )
            has_target = int(require_row(cur.fetchone())["n"]) > 0
            cur.execute(
                "SELECT count(*) AS n FROM kline_training_career_account WHERE owner_key = 'local'",
            )
            has_local = int(require_row(cur.fetchone())["n"]) > 0
            counts["kline_training_career_account"] = 0
            if has_local:
                if not has_target:
                    # 结算表外键指向账户但未级联更新：先复制账户，再迁移结算，最后删旧账户。
                    cur.execute(
                        "INSERT INTO kline_training_career_account "
                        "(owner_key, balance, cycle_no, loss_count, bankruptcy_count, "
                        " windfall_count, created_at, updated_at) "
                        "SELECT %s, balance, cycle_no, loss_count, bankruptcy_count, "
                        " windfall_count, created_at, now() "
                        "FROM kline_training_career_account WHERE owner_key = 'local'",
                        (owner,),
                    )
                    counts["kline_training_career_account"] = cur.rowcount
                cur.execute(
                    "UPDATE kline_training_career_settlement SET owner_key = %s "
                    "WHERE owner_key = 'local'",
                    (owner,),
                )
                counts["kline_training_career_settlement"] = cur.rowcount
                cur.execute(
                    "DELETE FROM kline_training_career_account WHERE owner_key = 'local'",
                )
            cur.execute(
                "UPDATE kline_training_session SET owner_key = %s WHERE owner_key = 'local'",
                (owner,),
            )
            counts["kline_training_session"] = cur.rowcount
        logger.info("存量数据已认领给超管 {}：{}", admin_user_id, counts)
        return counts


def _json_dumps(value: Mapping[str, Any]) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, default=str)


def get_auth_store(request: Request) -> AuthStore:
    store = getattr(request.app.state, "auth_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="鉴权存储未初始化")
    return store


def current_user(request: Request) -> dict[str, Any]:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    return user


def require_super(
    user: Annotated[dict[str, Any], Depends(current_user)],
) -> dict[str, Any]:
    if not user.get("is_super"):
        raise HTTPException(status_code=403, detail="仅超级管理员可操作")
    return user


def require_menu(code: str):
    def dependency(
        request: Request,
        user: Annotated[dict[str, Any], Depends(current_user)],
    ) -> dict[str, Any]:
        if user.get("is_super"):
            return user
        store = get_auth_store(request)
        if code not in store.menu_codes(int(user["user_id"]), False):
            raise HTTPException(status_code=403, detail="无此菜单权限")
        return user

    return dependency


def owner_scope(user: Mapping[str, Any]) -> int | None:
    """超管/系统身份返回 None（不过滤），普通用户返回自己的 user_id。"""
    return None if user.get("is_super") else int(user["user_id"])


def utcnow() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "SESSION_COOKIE",
    "SESSION_TTL",
    "SYSTEM_USER",
    "USERNAME_RE",
    "ROLE_CODE_RE",
    "AuthStore",
    "PgAuthStore",
    "current_user",
    "get_auth_store",
    "hash_password",
    "login_throttle",
    "new_session_token",
    "owner_scope",
    "require_menu",
    "require_super",
    "session_digest",
    "verify_password",
]
