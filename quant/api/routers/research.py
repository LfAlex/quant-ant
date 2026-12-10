"""研究档案与笔记端点（P2-7）。

档案来自决策报告等日内产物的自动归档，只读 + 手动补归档；
笔记为本地单用户 CRUD。数据表缺失时列表返回空集合，写接口按迁移未部署报错。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from psycopg.connection import Connection
from pydantic import BaseModel, Field

from quant.api.auth import owner_scope
from quant.core.db import get_conn
from quant.research.store import (
    ARCHIVE_TYPES,
    archive_current_decision,
    create_note,
    delete_note,
    get_archive,
    get_note,
    list_archives,
    list_notes,
    update_note,
)

router = APIRouter(prefix="/api/research", tags=["research"])


def research_conn() -> Iterator[Connection]:
    """可覆盖的依赖：测试注入独立 schema 的连接。"""
    with get_conn() as conn:
        yield conn


def _owner(request: Request) -> int | None:
    user = getattr(request.state, "user", None)
    return owner_scope(user) if user else None


class NoteCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = ""
    tags: list[str] = Field(default_factory=list)
    archive_id: int | None = Field(default=None, gt=0)
    trade_date: date | None = None
    strategy_id: int | None = Field(default=None, gt=0)
    symbol: str | None = Field(default=None, max_length=16)


class NoteUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    body: str | None = None
    tags: list[str] | None = None
    archive_id: int | None = Field(default=None, gt=0)
    trade_date: date | None = None
    strategy_id: int | None = Field(default=None, gt=0)
    symbol: str | None = Field(default=None, max_length=16)


@router.get("/archives")
def list_research_archives(
    conn: Annotated[Connection, Depends(research_conn)],
    archive_type: Annotated[str | None, Query(alias="type")] = None,
    symbol: Annotated[str | None, Query()] = None,
    strategy_id: Annotated[int | None, Query(gt=0)] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    if archive_type is not None and archive_type not in ARCHIVE_TYPES:
        raise HTTPException(status_code=400, detail=f"未知档案类型：{archive_type}")
    return list_archives(
        conn,
        archive_type=archive_type,
        symbol=symbol,
        strategy_id=strategy_id,
        q=q.strip() if q and q.strip() else None,
        limit=limit,
    )


@router.post("/archives/decision/{trade_date}")
def archive_decision_report(
    trade_date: date,
    conn: Annotated[Connection, Depends(research_conn)],
) -> dict[str, Any]:
    """把库里已生成的决策报告补归档；重复调用幂等。"""
    result = archive_current_decision(conn, trade_date)
    if result is None:
        raise HTTPException(status_code=404, detail=f"{trade_date} 没有决策报告可归档")
    item, created = result
    return {"item": item, "created": created}


@router.get("/archives/{archive_id}")
def research_archive_detail(
    archive_id: int,
    conn: Annotated[Connection, Depends(research_conn)],
) -> dict[str, Any]:
    item = get_archive(conn, archive_id)
    if item is None:
        raise HTTPException(status_code=404, detail="档案不存在")
    return item


@router.get("/notes")
def list_research_notes(
    request: Request,
    conn: Annotated[Connection, Depends(research_conn)],
    q: Annotated[str | None, Query(max_length=100)] = None,
    tag: Annotated[str | None, Query(max_length=32)] = None,
    symbol: Annotated[str | None, Query(max_length=16)] = None,
    archive_id: Annotated[int | None, Query(gt=0)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    return list_notes(
        conn,
        q=q.strip() if q and q.strip() else None,
        tag=tag,
        symbol=symbol,
        archive_id=archive_id,
        limit=limit,
        owner_id=_owner(request),
    )


@router.post("/notes", status_code=201)
def create_research_note(
    payload: NoteCreate,
    request: Request,
    conn: Annotated[Connection, Depends(research_conn)],
) -> dict[str, Any]:
    try:
        return create_note(conn, **payload.model_dump(), owner_id=_owner(request))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/notes/{note_id}")
def research_note_detail(
    note_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(research_conn)],
) -> dict[str, Any]:
    note = get_note(conn, note_id, _owner(request))
    if note is None:
        raise HTTPException(status_code=404, detail="笔记不存在")
    return note


@router.patch("/notes/{note_id}")
def update_research_note(
    note_id: int,
    payload: NoteUpdate,
    request: Request,
    conn: Annotated[Connection, Depends(research_conn)],
) -> dict[str, Any]:
    try:
        note = update_note(
            conn,
            note_id,
            payload.model_dump(exclude_unset=True),
            owner_id=_owner(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if note is None:
        raise HTTPException(status_code=404, detail="笔记不存在")
    return note


@router.delete("/notes/{note_id}", status_code=204)
def delete_research_note(
    note_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(research_conn)],
) -> Response:
    if not delete_note(conn, note_id, _owner(request)):
        raise HTTPException(status_code=404, detail="笔记不存在")
    return Response(status_code=204)


__all__ = ["router", "research_conn"]
