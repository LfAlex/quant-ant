"""LLM 主导分析（票 64）：证据包 → 提示词 → 结构化结论 → 落库。

- 默认关闭；`QUANT_LLM_ANALYSIS_ENABLED=1` 且存在密钥才调用外部 API，关闭时零网络；
- 输出必须过 pydantic 校验；非法把错误回喂重试 1 次，仍失败记 `schema_error`；
- 同 `(trade_date, symbol, model, evidence_hash)` 命中缓存，不重复计费；
- 结果只进 `llm_analysis` 展示/复盘，不回写 `strategy_signal`，不进入信号/交易路径。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Literal

from psycopg.connection import Connection
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from quant.core.logger import logger
from quant.core.version import code_version
from quant.llm.client import ChatClient, ChatResult
from quant.llm.evidence import EvidenceError, EvidencePack, build_evidence
from quant.llm.prompt import SYSTEM_PROMPT, build_user_prompt
from quant.llm.routing import RoutedChat, providers
from quant.llm.store import load_cached_analysis, save_analysis
from quant.reporting.decision import load_decision

STATUS_OK = "ok"
STATUS_SCHEMA_ERROR = "schema_error"
STATUS_LLM_ERROR = "llm_error"
STATUS_DISABLED = "disabled"
STATUS_FALLBACK = "fallback"


class RiskItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(min_length=1)
    severity: Literal["high", "medium", "low"]
    evidence_ids: list[str] = Field(min_length=1)


class CatalystItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(min_length=1)
    evidence_ids: list[str] = Field(min_length=1)


class LevelSet(BaseModel):
    model_config = ConfigDict(extra="ignore")

    entry: float | None = None
    stop: float | None = None
    target: float | None = None

    @model_validator(mode="after")
    def _positive(self) -> LevelSet:
        for name in ("entry", "stop", "target"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"levels.{name} 必须 >0，收到 {value}")
        return self


class Claim(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1)
    value: Any
    evidence_ids: list[str] = Field(min_length=1)


class Analysis(BaseModel):
    model_config = ConfigDict(extra="ignore")

    symbol: str = Field(min_length=1)
    conclusion: Literal["关注", "观望", "回避"]
    confidence: Literal["high", "medium", "low"]
    trend: str = Field(min_length=1)
    levels: LevelSet = Field(default_factory=LevelSet)
    risks: list[RiskItem] = Field(default_factory=list)
    catalysts: list[CatalystItem] = Field(default_factory=list)
    checklist: list[str] = Field(default_factory=list)
    thesis: str = Field(min_length=1, max_length=120)
    claims: list[Claim] = Field(min_length=1)
    missing: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _clean_ids(self) -> Analysis:
        for claim in self.claims:
            claim.evidence_ids = [_strip(item) for item in claim.evidence_ids if _strip(item)]
            if not claim.evidence_ids:
                raise ValueError(f"claim {claim.path} 缺少有效 evidence_ids")
        for item in [*self.risks, *self.catalysts]:
            item.evidence_ids = [_strip(value) for value in item.evidence_ids if _strip(value)]
            if not item.evidence_ids:
                raise ValueError("risk/catalyst 缺少有效 evidence_ids")
        self.thesis = self.thesis.strip()
        return self


@dataclass(frozen=True)
class AnalystSettings:
    enabled: bool | None = None
    model: str | None = None
    max_symbols: int = 10
    temperature: float = 0.2
    max_tokens: int = 900
    timeout: float = 20.0

    def resolved_enabled(self) -> bool:
        return _env_flag("QUANT_LLM_ANALYSIS_ENABLED") if self.enabled is None else self.enabled

    def resolved_model(self) -> str:
        return (
            self.model
            or os.getenv("QUANT_LLM_ANALYSIS_MODEL")
            or os.getenv("QUANT_DEEPSEEK_MODEL")
            or "deepseek-chat"
        )

    def resolved_max_symbols(self) -> int:
        if self.max_symbols:
            return max(1, int(self.max_symbols))
        return max(1, int(os.getenv("QUANT_LLM_ANALYSIS_MAX_SYMBOLS", "10")))

    def resolved_max_tokens(self) -> int:
        return int(os.getenv("QUANT_LLM_ANALYSIS_MAX_TOKENS", str(self.max_tokens)))

    def resolved_timeout(self) -> float:
        return float(os.getenv("QUANT_LLM_ANALYSIS_TIMEOUT", str(self.timeout)))


@dataclass
class AnalysisResult:
    symbol: str
    status: str
    model: str
    evidence_hash: str
    prompt_hash: str = ""
    analysis: dict[str, Any] | None = None
    error: str | None = None
    latency_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached: bool = False
    analysis_id: int | None = None
    fallback_card: dict[str, Any] = field(default_factory=dict)

    @property
    def display_status(self) -> str:
        return STATUS_OK if self.status == STATUS_OK else STATUS_FALLBACK

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "status": self.status,
            "display_status": self.display_status,
            "model": self.model,
            "evidence_hash": self.evidence_hash,
            "prompt_hash": self.prompt_hash,
            "analysis": self.analysis,
            "error": self.error,
            "latency_ms": self.latency_ms,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached": self.cached,
            "analysis_id": self.analysis_id,
            "fallback_card": self.fallback_card,
        }


class Analyst:
    """单票/单日前 N 只的分析入口。"""

    def __init__(
        self,
        *,
        conn: Connection | None = None,
        settings: AnalystSettings | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        client: ChatClient | Callable[[str, str], str | ChatResult] | None = None,
    ) -> None:
        self.conn = conn
        self.settings = settings or AnalystSettings()
        self.api_key = (
            api_key or os.getenv("DEEPSEEK_API_KEY") or os.getenv("QUANT_DEEPSEEK_API_KEY")
        )
        self.base_url = (
            base_url or os.getenv("QUANT_DEEPSEEK_BASE_URL") or "https://api.deepseek.com"
        ).rstrip("/")
        self.model = self.settings.resolved_model()
        self._client = client

    @property
    def enabled(self) -> bool:
        return self.settings.resolved_enabled()

    @property
    def available(self) -> bool:
        return self.enabled and (self._client is not None or bool(self.api_key or providers()))

    def analyze(self, pack: EvidencePack) -> AnalysisResult:
        evidence_hash = pack.evidence_hash
        if not self.enabled:
            return self._fallback(pack, STATUS_DISABLED, error="disabled")
        if self._client is None and not self.api_key and not providers():
            return self._fallback(pack, STATUS_DISABLED, error="no_api_key")

        cached = self._load_cached(pack, evidence_hash)
        if cached is not None:
            return cached

        prompt = build_user_prompt(pack)
        prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        analysis, error, call = self._call_once(prompt)
        if analysis is None:
            retry_prompt = (
                prompt
                + "\n\n上一次输出不合法："
                + (error or "未知错误")
                + "\n请重新输出一个严格符合 schema 的 JSON，不要输出任何解释。"
            )
            analysis, retry_error, retry_call = self._call_once(retry_prompt)
            call = retry_call or call
            if analysis is None:
                return self._record(
                    pack,
                    status=STATUS_SCHEMA_ERROR,
                    error=retry_error or error,
                    prompt_hash=prompt_hash,
                    call=call,
                )

        return self._record(
            pack,
            status=STATUS_OK,
            payload=analysis.model_dump(),
            prompt_hash=prompt_hash,
            call=call,
        )

    def run_for_date(
        self,
        conn: Connection,
        data_dir: Path | str,
        trade_date: date,
        *,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """只分析当日决策卡前 N 只；单票失败不影响其它票。"""
        if not self.available:
            return {"status": STATUS_DISABLED, "skipped": True, "count": 0, "analyses": []}
        payload = load_decision(conn, trade_date)
        if payload is None:
            return {"status": "unavailable", "skipped": True, "count": 0, "analyses": []}
        cards = payload.get("cards") or []
        cap = self.settings.resolved_max_symbols()
        target = min(cap, int(limit)) if limit is not None else cap
        self.conn = conn
        results: list[dict[str, Any]] = []
        for card in cards[: max(0, target)]:
            symbol = str(card.get("symbol") or "")
            try:
                pack = build_evidence(conn, data_dir, trade_date, symbol)
            except EvidenceError as exc:
                results.append(
                    {
                        "symbol": symbol,
                        "status": STATUS_FALLBACK,
                        "display_status": STATUS_FALLBACK,
                        "error": str(exc),
                    }
                )
                continue
            results.append(self.analyze(pack).to_dict())
        committed = sum(1 for item in results if item.get("status") == STATUS_OK)
        return {
            "status": STATUS_OK,
            "count": len(results),
            "committed": committed,
            "analyses": results,
        }

    # ---- 内部 ----

    def _call_once(self, prompt: str) -> tuple[Analysis | None, str | None, ChatResult | None]:
        try:
            result = self._call(prompt)
        except Exception as exc:  # noqa: BLE001 - 外部失败降级，不抛给链路
            logger.warning("LLM 分析调用失败：{}: {}", type(exc).__name__, exc)
            return None, f"{type(exc).__name__}: {exc}", None
        analysis, error = _parse(result.text)
        return analysis, error, result

    def _call(self, prompt: str) -> ChatResult:
        if isinstance(self._client, ChatClient):
            return self._client.chat(
                SYSTEM_PROMPT,
                prompt,
                temperature=self.settings.temperature,
                max_tokens=self.settings.resolved_max_tokens(),
                json_mode=True,
            )
        if callable(self._client):
            raw = self._client(SYSTEM_PROMPT, prompt)
            if isinstance(raw, ChatResult):
                return raw
            return ChatResult(text=str(raw), model=self.model, latency_ms=0)
        client = RoutedChat(
            api_key=self.api_key or "",
            base_url=self.base_url,
            model=self.model,
            timeout=self.settings.resolved_timeout(),
        )
        return client.chat(
            SYSTEM_PROMPT,
            prompt,
            temperature=self.settings.temperature,
            max_tokens=self.settings.resolved_max_tokens(),
            json_mode=True,
        )

    def _load_cached(self, pack: EvidencePack, evidence_hash: str) -> AnalysisResult | None:
        if self.conn is None:
            return None
        try:
            row = load_cached_analysis(
                self.conn,
                trade_date=pack.trade_date,
                symbol=pack.symbol,
                model=self.model,
                evidence_hash=evidence_hash,
            )
        except Exception as exc:  # noqa: BLE001 - 缓存不可用不应阻断分析
            logger.warning("LLM 分析缓存读取失败：{}: {}", type(exc).__name__, exc)
            return None
        if row is None:
            return None
        try:
            analysis = Analysis.model_validate(row["payload"])
        except ValidationError as exc:
            logger.warning("LLM 缓存 payload 不合法，忽略：{}", exc)
            return None
        return AnalysisResult(
            symbol=pack.symbol,
            status=STATUS_OK,
            model=self.model,
            evidence_hash=evidence_hash,
            prompt_hash=str(row.get("prompt_hash") or ""),
            analysis=analysis.model_dump(),
            latency_ms=row.get("latency_ms"),
            prompt_tokens=row.get("prompt_tokens"),
            completion_tokens=row.get("completion_tokens"),
            cached=True,
            analysis_id=int(row["analysis_id"]),
        )

    def _record(
        self,
        pack: EvidencePack,
        *,
        status: str,
        payload: dict[str, Any] | None = None,
        error: str | None = None,
        prompt_hash: str = "",
        call: ChatResult | None = None,
    ) -> AnalysisResult:
        result = AnalysisResult(
            symbol=pack.symbol,
            status=status,
            model=self.model,
            evidence_hash=pack.evidence_hash,
            prompt_hash=prompt_hash,
            analysis=payload,
            error=error,
            latency_ms=call.latency_ms if call is not None else None,
            prompt_tokens=call.prompt_tokens if call is not None else None,
            completion_tokens=call.completion_tokens if call is not None else None,
            fallback_card=pack.deterministic_card if status != STATUS_OK else {},
        )
        if self.conn is None:
            return result
        try:
            analysis_id = save_analysis(
                self.conn,
                trade_date=pack.trade_date,
                symbol=pack.symbol,
                model=self.model,
                prompt_hash=prompt_hash,
                evidence_hash=pack.evidence_hash,
                status=status,
                payload=payload,
                error=error,
                latency_ms=result.latency_ms,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                code_version=code_version(),
            )
            self.conn.commit()
            result.analysis_id = analysis_id
        except Exception as exc:  # noqa: BLE001 - 落库失败不改变分析结果
            logger.warning("LLM 分析落库失败：{}: {}", type(exc).__name__, exc)
            with suppress(Exception):
                self.conn.rollback()
        return result

    def _fallback(self, pack: EvidencePack, status: str, *, error: str) -> AnalysisResult:
        return AnalysisResult(
            symbol=pack.symbol,
            status=status,
            model=self.model,
            evidence_hash=pack.evidence_hash,
            error=error,
            fallback_card=pack.deterministic_card,
        )


def _parse(text: str) -> tuple[Analysis | None, str | None]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end < start:
        return None, "响应中找不到 JSON 对象"
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        return None, f"JSONDecodeError: {exc}"
    try:
        return Analysis.model_validate(data), None
    except ValidationError as exc:
        return None, str(exc)[:1200]


def _strip(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")
