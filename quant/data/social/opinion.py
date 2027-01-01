"""帖子观点抽取（票 72）：默认关闭，关闭时零网络调用。

只对已补全正文的帖子做一次结构化抽取，结果落 `social_post_analysis`，与
`llm_analysis`（决策卡）隔离。`quote` 必须是正文的连续子串，否则记 `quote_mismatch`，
用于回查原文、防止模型编造。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, LiteralString

from psycopg.connection import Connection
from pydantic import BaseModel, ConfigDict, ValidationError

from quant.core.logger import logger
from quant.core.version import code_version
from quant.data.social.base import clean_text
from quant.data.social.store import save_post_analysis
from quant.llm.client import ChatClient, ChatResult

STATUS_DISABLED = "disabled"
STATUS_OK = "ok"
STATUS_SCHEMA_ERROR = "schema_error"
STATUS_QUOTE_MISMATCH = "quote_mismatch"
STATUS_LLM_ERROR = "llm_error"

SYSTEM_PROMPT = (
    "你是 A 股社区帖子观点抽取器。只输出 JSON："
    '{"stance":"看多|看空|中性","horizon":"短线|波段|长线|未知",'
    '"theme":"不超过20字","quote":"原文中支持结论的一句连续原话"}。'
    "quote 必须逐字摘自帖子正文，不得改写、拼接或补全；无法判断时 stance 取中性。"
)
_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.S)


class PostOpinion(BaseModel):
    model_config = ConfigDict(extra="ignore")

    stance: Literal["看多", "看空", "中性"]
    horizon: Literal["短线", "波段", "长线", "未知"] = "未知"
    theme: str = ""
    quote: str = ""


@dataclass(frozen=True)
class OpinionSettings:
    enabled: bool | None = None
    model: str | None = None
    max_posts: int = 100
    min_chars: int = 60
    max_chars: int = 2000
    temperature: float = 0.0
    max_tokens: int = 220
    timeout: float = 20.0

    def resolved_enabled(self) -> bool:
        if self.enabled is not None:
            return self.enabled
        return _env_flag("QUANT_SOCIAL_OPINION_ENABLED")

    def resolved_model(self) -> str:
        return (
            self.model
            or os.getenv("QUANT_SOCIAL_OPINION_MODEL")
            or os.getenv("QUANT_DEEPSEEK_MODEL")
            or "deepseek-chat"
        )


@dataclass
class OpinionReport:
    status: str = STATUS_DISABLED
    candidates: int = 0
    analyzed: int = 0
    invalid: int = 0
    failed: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "candidates": self.candidates,
            "analyzed": self.analyzed,
            "invalid": self.invalid,
            "failed": self.failed,
            "skipped": self.skipped,
            "errors": self.errors[:10],
        }


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def parse_opinion(text: str) -> PostOpinion:
    raw = str(text or "").strip()
    match = _JSON_BLOCK_RE.search(raw)
    if match:
        raw = match.group(0)
    return PostOpinion.model_validate(json.loads(raw))


class PostOpinionExtractor:
    def __init__(
        self,
        *,
        conn: Connection | None = None,
        settings: OpinionSettings | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        client: ChatClient | None = None,
    ) -> None:
        self.conn = conn
        self.settings = settings or OpinionSettings()
        self.api_key = (
            api_key or os.getenv("DEEPSEEK_API_KEY") or os.getenv("QUANT_DEEPSEEK_API_KEY")
        )
        self.base_url = (
            base_url or os.getenv("QUANT_DEEPSEEK_BASE_URL") or "https://api.deepseek.com"
        ).rstrip("/")
        self.model = self.settings.resolved_model()
        self.client = client

    @property
    def enabled(self) -> bool:
        return self.settings.resolved_enabled()

    @property
    def available(self) -> bool:
        return self.enabled and (self.client is not None or bool(self.api_key))

    def run(
        self,
        conn: Connection,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        platforms: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> OpinionReport:
        report = OpinionReport()
        if not self.enabled:
            return report
        if not self.available:
            report.status = STATUS_DISABLED
            report.errors.append("no_api_key")
            return report
        report.status = STATUS_OK
        rows = _load_candidates(
            conn,
            since=since,
            until=until,
            platforms=platforms,
            limit=limit if limit is not None else self.settings.max_posts,
            min_chars=self.settings.min_chars,
        )
        report.candidates = len(rows)
        known = _existing_hashes(conn, self.model)
        version = code_version()
        client = self.client or ChatClient(
            api_key=self.api_key or "",
            base_url=self.base_url,
            model=self.model,
            timeout=self.settings.timeout,
        )
        for platform, post_id, body in rows:
            content_hash = _hash(body)
            if (platform, post_id, content_hash) in known:
                report.skipped += 1
                continue
            try:
                result = client.chat(
                    SYSTEM_PROMPT,
                    _user_prompt(body, self.settings.max_chars),
                    temperature=self.settings.temperature,
                    max_tokens=self.settings.max_tokens,
                    json_mode=True,
                )
            except Exception as exc:  # noqa: BLE001 - 单帖失败不阻断整批
                logger.warning("观点抽取失败 {} {}：{}", platform, post_id, exc)
                _record(
                    conn,
                    platform,
                    post_id,
                    self.model,
                    content_hash,
                    status=STATUS_LLM_ERROR,
                    error=f"{type(exc).__name__}: {exc}",
                    version=version,
                )
                report.failed += 1
                report.errors.append(f"{platform}:{post_id}: {exc}")
                continue

            _store_result(
                conn,
                platform=platform,
                post_id=post_id,
                model=self.model,
                content_hash=content_hash,
                body=body,
                result=result,
                report=report,
                version=version,
            )
        conn.commit()
        return report


def _user_prompt(body: str, max_chars: int) -> str:
    text = clean_text(body)
    if len(text) > max(200, int(max_chars)):
        text = text[: max(200, int(max_chars))]
    return f"帖子正文：\n{text}\n\n请输出 JSON。"


def _store_result(
    conn: Connection,
    *,
    platform: str,
    post_id: str,
    model: str,
    content_hash: str,
    body: str,
    result: ChatResult,
    report: OpinionReport,
    version: str | None,
) -> None:
    try:
        opinion = parse_opinion(result.text)
    except (ValidationError, ValueError, json.JSONDecodeError) as exc:
        _record(
            conn,
            platform,
            post_id,
            model,
            content_hash,
            status=STATUS_SCHEMA_ERROR,
            error=str(exc)[:300],
            result=result,
            version=version,
        )
        report.invalid += 1
        report.errors.append(f"{platform}:{post_id}: schema_error")
        return
    quote = clean_text(opinion.quote)
    if quote and quote not in clean_text(body):
        _record(
            conn,
            platform,
            post_id,
            model,
            content_hash,
            status=STATUS_QUOTE_MISMATCH,
            stance=opinion.stance,
            horizon=opinion.horizon,
            theme=opinion.theme,
            quote=quote,
            error="quote not in body",
            result=result,
            version=version,
        )
        report.invalid += 1
        return
    _record(
        conn,
        platform,
        post_id,
        model,
        content_hash,
        status=STATUS_OK,
        stance=opinion.stance,
        horizon=opinion.horizon,
        theme=clean_text(opinion.theme)[:64],
        quote=quote or None,
        result=result,
        version=version,
    )
    report.analyzed += 1


def _record(
    conn: Connection,
    platform: str,
    post_id: str,
    model: str,
    content_hash: str,
    *,
    status: str,
    stance: str | None = None,
    horizon: str | None = None,
    theme: str | None = None,
    quote: str | None = None,
    error: str | None = None,
    result: ChatResult | None = None,
    version: str | None = None,
) -> None:
    save_post_analysis(
        conn,
        platform=platform,
        post_id=post_id,
        model=model,
        content_hash=content_hash,
        prompt_hash=_hash(SYSTEM_PROMPT),
        status=status,
        stance=stance,
        horizon=horizon,
        theme=theme,
        quote=quote,
        error=error,
        latency_ms=result.latency_ms if result else None,
        prompt_tokens=result.prompt_tokens if result else None,
        completion_tokens=result.completion_tokens if result else None,
        code_version=version,
    )


def _load_candidates(
    conn: Connection,
    *,
    since: datetime | None,
    until: datetime | None,
    platforms: Sequence[str] | None,
    limit: int,
    min_chars: int,
) -> list[tuple[str, str, str]]:
    clauses: list[LiteralString] = [
        "detail_status = 'ok'",
        "COALESCE(char_length(body), 0) >= %s",
    ]
    params: list[Any] = [max(1, int(min_chars))]
    enabled = [p for p in (platforms or ("taoguba", "ths")) if p]
    if enabled:
        clauses.append("platform = ANY(%s)")
        params.append(enabled)
    if since is not None:
        clauses.append("published_at >= %s")
        params.append(since)
    if until is not None:
        clauses.append("published_at <= %s")
        params.append(until)
    params.append(max(1, int(limit)))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT platform, post_id, body
            FROM social_post
            WHERE {" AND ".join(clauses)}
            ORDER BY published_at DESC
            LIMIT %s
            """,
            params,
        )
        return [
            (str(platform), str(post_id), str(body)) for platform, post_id, body in cur.fetchall()
        ]


def _existing_hashes(conn: Connection, model: str) -> set[tuple[str, str, str]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT platform, post_id, content_hash
            FROM social_post_analysis
            WHERE model = %s AND status IN ('ok', 'quote_mismatch', 'schema_error')
            """,
            (model,),
        )
        return {
            (str(platform), str(post_id), str(hash_)) for platform, post_id, hash_ in cur.fetchall()
        }


__all__ = [
    "OpinionReport",
    "OpinionSettings",
    "PostOpinion",
    "PostOpinionExtractor",
    "STATUS_DISABLED",
    "STATUS_OK",
    "STATUS_QUOTE_MISMATCH",
    "STATUS_SCHEMA_ERROR",
    "parse_opinion",
]
