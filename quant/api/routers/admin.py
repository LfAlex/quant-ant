"""用户/角色/菜单管理（仅超级管理员）。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from quant.api.auth import (
    ROLE_CODE_RE,
    USERNAME_RE,
    get_auth_store,
    hash_password,
    require_super,
)
from quant.api.pipeline_lock import LockReleaseError, lock_status, release_lock
from quant.core.db import connect as default_connect

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_super)])


class UserCreateRequest(BaseModel):
    username: str
    display_name: str = ""
    password: str = Field(min_length=8, max_length=128)
    role_code: str = "default"


class UserUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=64)
    role_code: str | None = None
    is_active: bool | None = None


class PasswordResetRequest(BaseModel):
    password: str = Field(min_length=8, max_length=128)


class RoleCreateRequest(BaseModel):
    code: str
    name: str = Field(min_length=1, max_length=64)
    description: str = ""


class RoleUpdateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = ""


class RoleMenusRequest(BaseModel):
    menu_ids: list[int] = Field(default_factory=list)


class MenuUpdateRequest(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=64)
    visible: bool | None = None
    sort: int | None = None
    group_sort: int | None = None


def _store(request: Request):
    return get_auth_store(request)


def _user_out(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "display_name": row.get("display_name") or row["username"],
        "role_id": row["role_id"],
        "role_code": row["role_code"],
        "role_name": row["role_name"],
        "is_super": bool(row["is_super"]),
        "is_active": bool(row["is_active"]),
        "must_change_password": bool(row.get("must_change_password")),
        "last_login_at": row.get("last_login_at"),
        "created_at": row.get("created_at"),
    }


@router.get("/users")
def list_users(request: Request) -> list[dict[str, Any]]:
    return [_user_out(row) for row in _store(request).list_users()]


@router.post("/users", status_code=201)
def create_user(
    payload: UserCreateRequest,
    request: Request,
    actor: Annotated[dict[str, Any], Depends(require_super)],
) -> dict[str, Any]:
    username = payload.username.strip()
    if not USERNAME_RE.match(username):
        raise HTTPException(
            status_code=422,
            detail="用户名需为 3~32 位字母、数字、下划线、点或连字符",
        )
    store = _store(request)
    role = store.role_by_code(payload.role_code)
    if role is None:
        raise HTTPException(status_code=422, detail=f"角色不存在：{payload.role_code}")
    try:
        password_hash = hash_password(payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        user = store.create_user(
            username,
            payload.display_name.strip() or username,
            password_hash,
            int(role["role_id"]),
        )
    except Exception as exc:  # 唯一约束冲突
        if "app_user_username_key" in str(exc):
            raise HTTPException(status_code=409, detail="用户名已存在") from exc
        raise
    store.audit(
        int(actor["user_id"]),
        "admin.user_create",
        username,
        {"role_code": payload.role_code},
    )
    return _user_out(user)


@router.patch("/users/{user_id}")
def update_user(
    user_id: int,
    payload: UserUpdateRequest,
    request: Request,
    actor: Annotated[dict[str, Any], Depends(require_super)],
) -> dict[str, Any]:
    store = _store(request)
    target = next((row for row in store.list_users() if int(row["user_id"]) == user_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    fields: dict[str, Any] = {}
    if payload.display_name is not None:
        fields["display_name"] = payload.display_name.strip()
    if payload.role_code is not None:
        role = store.role_by_code(payload.role_code)
        if role is None:
            raise HTTPException(status_code=422, detail=f"角色不存在：{payload.role_code}")
        fields["role_id"] = int(role["role_id"])
    if payload.is_active is not None:
        fields["is_active"] = payload.is_active
    losing_super = bool(target["is_super"]) and (
        fields.get("is_active") is False
        or ("role_id" in fields and fields["role_id"] != target["role_id"])
    )
    if losing_super and store.count_active_supers() <= 1:
        raise HTTPException(status_code=409, detail="至少保留一个启用的超级管理员")
    updated = store.update_user(user_id, fields)
    if fields.get("is_active") is False:
        store.delete_user_sessions(user_id)
    store.audit(int(actor["user_id"]), "admin.user_update", target["username"], fields)
    return _user_out(updated)


@router.post("/users/{user_id}/reset-password")
def reset_password(
    user_id: int,
    payload: PasswordResetRequest,
    request: Request,
    actor: Annotated[dict[str, Any], Depends(require_super)],
) -> dict[str, bool]:
    store = _store(request)
    target = next((row for row in store.list_users() if int(row["user_id"]) == user_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    try:
        password_hash = hash_password(payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    store.set_password(user_id, password_hash, must_change=True)
    store.delete_user_sessions(user_id)
    store.audit(int(actor["user_id"]), "admin.password_reset", target["username"], {})
    return {"ok": True}


@router.get("/roles")
def list_roles(request: Request) -> list[dict[str, Any]]:
    return [
        {
            "role_id": row["role_id"],
            "code": row["code"],
            "name": row["name"],
            "description": row.get("description") or "",
            "is_super": bool(row["is_super"]),
            "is_system": bool(row["is_system"]),
            "menu_ids": [int(value) for value in (row.get("menu_ids") or [])],
            "user_count": int(row.get("user_count") or 0),
        }
        for row in _store(request).list_roles()
    ]


@router.post("/roles", status_code=201)
def create_role(
    payload: RoleCreateRequest,
    request: Request,
    actor: Annotated[dict[str, Any], Depends(require_super)],
) -> dict[str, Any]:
    code = payload.code.strip()
    if not ROLE_CODE_RE.match(code):
        raise HTTPException(
            status_code=422,
            detail="角色编码需为 2~32 位小写字母/数字/下划线且以字母开头",
        )
    store = _store(request)
    if store.role_by_code(code) is not None:
        raise HTTPException(status_code=409, detail="角色编码已存在")
    role = store.create_role(code, payload.name.strip(), payload.description.strip())
    store.audit(int(actor["user_id"]), "admin.role_create", code, {})
    return {
        "role_id": role["role_id"],
        "code": role["code"],
        "name": role["name"],
        "description": role.get("description") or "",
        "is_super": False,
        "is_system": False,
        "menu_ids": [],
        "user_count": 0,
    }


@router.patch("/roles/{role_id}")
def update_role(
    role_id: int,
    payload: RoleUpdateRequest,
    request: Request,
    actor: Annotated[dict[str, Any], Depends(require_super)],
) -> dict[str, Any]:
    store = _store(request)
    try:
        role = store.get_role(role_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="角色不存在") from exc
    updated = store.update_role(role_id, payload.name.strip(), payload.description.strip())
    store.audit(int(actor["user_id"]), "admin.role_update", role["code"], {})
    return {
        "role_id": updated["role_id"],
        "code": updated["code"],
        "name": updated["name"],
        "description": updated.get("description") or "",
        "is_super": bool(updated["is_super"]),
        "is_system": bool(updated["is_system"]),
    }


@router.put("/roles/{role_id}/menus")
def set_role_menus(
    role_id: int,
    payload: RoleMenusRequest,
    request: Request,
    actor: Annotated[dict[str, Any], Depends(require_super)],
) -> dict[str, Any]:
    store = _store(request)
    try:
        role = store.get_role(role_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="角色不存在") from exc
    if role["is_super"]:
        raise HTTPException(status_code=409, detail="超级管理员角色固定拥有全部菜单")
    menus = {int(row["menu_id"]): row for row in store.list_menus()}
    unknown = [menu_id for menu_id in payload.menu_ids if menu_id not in menus]
    if unknown:
        raise HTTPException(status_code=422, detail=f"菜单不存在：{unknown}")
    forbidden = [menu_id for menu_id in payload.menu_ids if menus[menu_id]["admin_only"]]
    if forbidden:
        raise HTTPException(status_code=422, detail="系统管理菜单不可授予非超管角色")
    store.set_role_menus(role_id, payload.menu_ids)
    store.audit(
        int(actor["user_id"]),
        "admin.role_menus",
        role["code"],
        {"menu_ids": payload.menu_ids},
    )
    return {"ok": True, "menu_ids": payload.menu_ids}


@router.delete("/roles/{role_id}", status_code=204)
def delete_role(
    role_id: int,
    request: Request,
    actor: Annotated[dict[str, Any], Depends(require_super)],
) -> None:
    store = _store(request)
    try:
        role = store.get_role(role_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="角色不存在") from exc
    if role["is_system"]:
        raise HTTPException(status_code=409, detail="系统角色不可删除")
    if any(int(row["role_id"]) == role_id for row in store.list_users()):
        raise HTTPException(status_code=409, detail="仍有用户使用该角色，先调整用户角色")
    store.delete_role(role_id)
    store.audit(int(actor["user_id"]), "admin.role_delete", role["code"], {})


@router.get("/menus")
def list_menus(request: Request) -> list[dict[str, Any]]:
    return _store(request).list_menus()


@router.patch("/menus/{menu_id}")
def update_menu(
    menu_id: int,
    payload: MenuUpdateRequest,
    request: Request,
    actor: Annotated[dict[str, Any], Depends(require_super)],
) -> dict[str, Any]:
    store = _store(request)
    fields = payload.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(status_code=422, detail="没有需要更新的字段")
    try:
        updated = store.update_menu(menu_id, fields)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="菜单不存在") from exc
    store.audit(int(actor["user_id"]), "admin.menu_update", updated["code"], fields)
    return updated


@router.get("/audit")
def list_audit(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    return _store(request).list_audit(limit)


@router.get("/pipeline-lock")
def get_pipeline_lock() -> dict[str, Any]:
    conn = default_connect()
    try:
        return lock_status(conn)
    finally:
        conn.close()


@router.post("/pipeline-lock/release")
def release_pipeline_lock(
    request: Request,
    actor: Annotated[dict[str, Any], Depends(require_super)],
) -> dict[str, Any]:
    conn = default_connect()
    try:
        result = release_lock(conn)
    except LockReleaseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        conn.close()
    _store(request).audit(
        int(actor["user_id"]),
        "admin.pipeline_lock_release",
        "pipeline_lock",
        {
            "terminated": result["terminated"],
            "abandoned_runs": result["abandoned_runs"],
        },
    )
    return result
