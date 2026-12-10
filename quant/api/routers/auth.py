"""登录、会话与个人设置接口。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from quant.api.auth import (
    SESSION_COOKIE,
    SESSION_TTL,
    USERNAME_RE,
    current_user,
    get_auth_store,
    hash_password,
    login_throttle,
    new_session_token,
    session_digest,
    utcnow,
    verify_password,
)
from quant.core.logger import logger

router = APIRouter(tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class BootstrapRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field(default="", max_length=64)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class PreferencesUpdate(BaseModel):
    settings: dict[str, Any]


def _public_user(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "display_name": row.get("display_name") or row["username"],
        "role_code": row["role_code"],
        "role_name": row["role_name"],
        "is_super": bool(row["is_super"]),
        "must_change_password": bool(row.get("must_change_password")),
    }


@router.get("/auth/status")
def auth_status(request: Request) -> dict[str, bool]:
    """公开探测：系统是否已创建首个用户（前端据此显示引导页）。"""
    store = get_auth_store(request)
    return {"initialized": bool(store.list_users())}


@router.post("/auth/bootstrap")
def bootstrap(payload: BootstrapRequest, request: Request, response: Response) -> dict[str, Any]:
    """首次初始化：无任何用户时创建初代超管，并认领存量个人数据。"""
    store = get_auth_store(request)
    if store.list_users():
        raise HTTPException(status_code=403, detail="系统已初始化，请使用账号登录")
    username = payload.username.strip()
    if not USERNAME_RE.match(username):
        raise HTTPException(status_code=422, detail="用户名需为 3~32 位字母/数字/下划线")
    try:
        password_hash = hash_password(payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    role = store.role_by_code("super_admin")
    if role is None:
        raise HTTPException(status_code=503, detail="系统角色缺失，请先执行数据库迁移")
    user = store.create_user(
        username, payload.display_name.strip() or username, password_hash, int(role["role_id"])
    )
    claimed = store.claim_legacy_data(int(user["user_id"]))
    token, digest = new_session_token()
    store.create_session(int(user["user_id"]), digest, utcnow() + SESSION_TTL)
    store.update_login(int(user["user_id"]))
    store.audit(int(user["user_id"]), "auth.bootstrap", username, {"claimed": claimed})
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        path="/",
    )
    logger.info("首次初始化超管 {}，存量认领 {}", username, claimed)
    menus = store.menus_for_user(int(user["user_id"]), True)
    return {
        "user": _public_user({**user, "is_super": True}),
        "menus": menus,
        "preferences": store.get_preferences(int(user["user_id"])),
    }


@router.post("/auth/login")
def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    store = get_auth_store(request)
    throttle_key = payload.username.strip().lower()
    wait = login_throttle.blocked(throttle_key)
    if wait:
        raise HTTPException(status_code=429, detail=f"登录失败次数过多，请 {wait} 秒后再试")
    row = store.find_user(payload.username.strip())
    if row is None or not verify_password(payload.password, row["password_hash"]):
        login_throttle.fail(throttle_key)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not row["is_active"]:
        raise HTTPException(status_code=403, detail="账号已停用")
    login_throttle.reset(throttle_key)
    token, digest = new_session_token()
    store.create_session(int(row["user_id"]), digest, utcnow() + SESSION_TTL)
    store.update_login(int(row["user_id"]))
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        path="/",
    )
    menus = store.menus_for_user(int(row["user_id"]), bool(row["is_super"]))
    logger.info("用户登录：{}", row["username"])
    return {
        "user": _public_user(row),
        "menus": menus,
        "preferences": store.get_preferences(int(row["user_id"])),
    }


@router.post("/auth/logout")
def logout(request: Request, response: Response) -> dict[str, bool]:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        get_auth_store(request).delete_session(session_digest(token))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/me")
def me(
    request: Request,
    user: Annotated[dict[str, Any], Depends(current_user)],
) -> dict[str, Any]:
    store = get_auth_store(request)
    menus = store.menus_for_user(int(user["user_id"]), bool(user.get("is_super")))
    preferences = store.get_preferences(int(user["user_id"])) if int(user["user_id"]) else {}
    return {
        "user": _public_user({**user, "role_name": user.get("role_name") or ""}),
        "menus": menus,
        "preferences": preferences,
    }


@router.put("/auth/password")
def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    response: Response,
    user: Annotated[dict[str, Any], Depends(current_user)],
) -> dict[str, bool]:
    if int(user["user_id"]) == 0:
        raise HTTPException(status_code=400, detail="系统身份不能改密")
    store = get_auth_store(request)
    row = store.find_user(user["username"])
    if row is None or not verify_password(payload.current_password, row["password_hash"]):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    try:
        new_hash = hash_password(payload.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    store.set_password(int(user["user_id"]), new_hash, must_change=False)
    token = request.cookies.get(SESSION_COOKIE)
    keep = session_digest(token) if token else None
    store.delete_user_sessions(int(user["user_id"]), keep=keep)
    store.audit(int(user["user_id"]), "auth.password_change", user["username"], {})
    if keep is None:
        response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/me/preferences")
def get_preferences(
    request: Request,
    user: Annotated[dict[str, Any], Depends(current_user)],
) -> dict[str, Any]:
    if int(user["user_id"]) == 0:
        return {"settings": {}}
    return {"settings": get_auth_store(request).get_preferences(int(user["user_id"]))}


@router.put("/me/preferences")
def put_preferences(
    payload: PreferencesUpdate,
    request: Request,
    user: Annotated[dict[str, Any], Depends(current_user)],
) -> dict[str, Any]:
    if int(user["user_id"]) == 0:
        return {"settings": payload.settings}
    store = get_auth_store(request)
    merged = {**store.get_preferences(int(user["user_id"])), **payload.settings}
    return {"settings": store.save_preferences(int(user["user_id"]), merged)}
