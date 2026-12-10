"""AI 反馈与模型对比端点（P2-8）。

反馈是本地单用户的人工抽检信号，只用于看板聚合，不进入信号/回测/交易路径。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from psycopg.connection import Connection
from pydantic import BaseModel, Field

from quant.api.auth import owner_scope
from quant.core.db import get_conn
from quant.llm.review import (
    clear_feedback,
    model_comparison,
    recent_feedback,
    save_feedback,
)

router = APIRouter(prefix="/api/llm", tags=["llm-review"])


def llm_conn() -> Iterator[Connection]:
    """可覆盖的依赖：测试注入独立 schema 的连接。"""
    with get_conn() as conn:
        yield conn


class FeedbackRequest(BaseModel):
    verdict: Literal["useful", "not_useful"]
    note: str = Field(default="", max_length=2000)


def _owner(request: Request) -> int | None:
    user = getattr(request.state, "user", None)
    return owner_scope(user) if user else None


@router.get("/model-comparison")
def get_model_comparison(
    conn: Annotated[Connection, Depends(llm_conn)],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
) -> dict[str, Any]:
    return model_comparison(conn, days=days)


@router.get("/feedback")
def list_feedback(
    request: Request,
    conn: Annotated[Connection, Depends(llm_conn)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    items = recent_feedback(conn, limit=limit, owner_id=_owner(request))
    return {"items": items, "count": len(items)}


@router.post("/analyses/{analysis_id}/feedback")
def submit_feedback(
    analysis_id: int,
    payload: FeedbackRequest,
    request: Request,
    conn: Annotated[Connection, Depends(llm_conn)],
) -> dict[str, Any]:
    try:
        item = save_feedback(
            conn,
            analysis_id,
            payload.verdict,
            payload.note.strip(),
            owner_id=_owner(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(status_code=404, detail=f"LLM 分析 {analysis_id} 不存在")
    return item


@router.delete("/analyses/{analysis_id}/feedback", status_code=204)
def remove_feedback(
    analysis_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(llm_conn)],
) -> Response:
    if not clear_feedback(conn, analysis_id, _owner(request)):
        raise HTTPException(status_code=404, detail="该分析还没有反馈")
    return Response(status_code=204)


__all__ = ["router", "llm_conn"]
