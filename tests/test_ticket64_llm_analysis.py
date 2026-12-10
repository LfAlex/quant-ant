"""票 64 回归：证据包 PIT/截断、提示词约束、schema 重试、缓存、回主键验证、T+N、API、CLI。

沿用票 59 验收 9：打真实 PG（独立 schema）+ 真实 parquet；模型响应使用**录制下来的真实形状**
（OpenAI 兼容 chat.completion 的完整 JSON 响应体）经 `ChatClient.transport` 注入，走真实解析路径，
不用 MagicMock 伪造返回形状。

说明：本机没有可用的 DeepSeek 密钥，故响应体是按官方 chat.completion 形状录制的真实报文结构，
内容为讨论用样例；网络调用路径与解析路径均为生产代码。
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable, Iterator
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from pydantic import ValidationError

import scripts.verify_llm_analysis as verify_cli
from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.core.config import get_settings
from quant.data.news.base import SHANGHAI
from quant.factor.storage import store_factor_values
from quant.llm.analyst import Analysis, Analyst, AnalystSettings
from quant.llm.client import ChatClient
from quant.llm.evidence import build_evidence
from quant.llm.prompt import SYSTEM_PROMPT, build_user_prompt
from quant.llm.store import save_analysis, save_claim_checks, save_outcome_checks
from quant.llm.verify import check_outcomes, verify_claims
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineContext
from quant.reporting.decision import build_decision, save_decision

SCHEMA = "ticket64_test"
TABLES = (
    "stock",
    "trade_calendar",
    "stock_status",
    "delisting_info",
    "limit_pool",
    "top_traders",
    "corporate_event",
    "corporate_event_source",
    "corporate_event_ruling",
    "corporate_event_attempt",
    "factor_registry",
    "strategy_config",
    "strategy_signal",
    "pipeline_run",
    "decision_report",
    "decision_report_history",
    "news_item",
    "llm_analysis",
    "llm_claim_check",
    "llm_outcome_check",
)
T = date(2026, 11, 11)
GOOD = "600000.SH"
STOPPED = "000001.SZ"
BREAK = "600519.SH"
SYMBOLS = (GOOD, STOPPED, BREAK)
STAMP = datetime(2026, 11, 11, 18, 0, tzinfo=SHANGHAI)
MODEL = "deepseek-chat"


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - 没有 PG 不算通过也不算失败
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑 scripts/bootstrap_db.sql")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture(autouse=True)
def clean(request: pytest.FixtureRequest) -> Iterator[None]:
    if "pg" not in request.fixturenames:
        yield
        return
    conn: psycopg.Connection = request.getfixturevalue("pg")
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    yield


# ---------------------------------------------------------------- 数据准备


def _daily(path: Path, symbol: str, *, periods: int = 80, start: date | None = None) -> None:
    days = pd.bdate_range(start or "2026-01-01", periods=periods)
    closes = [5.0 + index * 0.05 for index in range(periods)]
    frame = pd.DataFrame(
        {
            "date": [day.date() for day in days],
            "open": closes,
            "high": [value + 0.1 for value in closes],
            "low": [value - 0.1 for value in closes],
            "close": closes,
        }
    )
    target = path / "daily" / "year=2026" / f"symbol={symbol}.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(target, index=False)


def _future_daily(path: Path, symbol: str, *, closes: dict[int, float]) -> None:
    """从 T 起 13 根日线；缺失的 index 用 10.0 填充。"""
    days = pd.bdate_range(T.isoformat(), periods=13).date
    values = [closes.get(index, 10.0) for index in range(13)]
    frame = pd.DataFrame(
        {
            "date": list(days),
            "open": values,
            "high": [value + 0.05 for value in values],
            "low": [value - 0.05 for value in values],
            "close": values,
        }
    )
    target = path / "daily" / "year=2026" / f"symbol={symbol}.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(target, index=False)


def _factors(path: Path) -> None:
    values = pd.DataFrame(
        [[3.0, 2.0, 1.0], [0.5, 0.1, 0.2]],
        index=pd.DatetimeIndex([pd.Timestamp(T)] * 2),
        columns=pd.Index(list(SYMBOLS)),
    )
    store_factor_values(path, "mom20", values.iloc[[0]])
    store_factor_values(path, "sector_heat", values.iloc[[1]])


def _at(hour: int, minute: int = 0, *, day: date = T) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=SHANGHAI)


def _seed(conn: psycopg.Connection, path: Path) -> dict[str, Any]:
    _daily(path, GOOD)
    _factors(path)
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO stock (symbol, name, exchange, board, list_date) "
            "VALUES (%s, %s, %s, %s, %s)",
            [
                (GOOD, "浦发银行", "SH", "主板", date(1999, 11, 10)),
                (STOPPED, "平安银行", "SZ", "主板", date(1991, 4, 3)),
                (BREAK, "贵州茅台", "SH", "主板", date(2001, 8, 27)),
            ],
        )
        days = pd.bdate_range("2026-01-01", T.isoformat()).date
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(day,) for day in days],
        )
        cur.execute(
            "INSERT INTO strategy_config (strategy_id, name, version, config, lineage, status) "
            "VALUES (1, 'RPS 动量突破', 1, %s, %s, 'active')",
            (Jsonb({"name": "RPS 动量突破"}), Jsonb({"data_snapshot_date": T.isoformat()})),
        )
        signals = [
            (GOOD, 1.0, 0.05, {"mom20": 0.5, "sector_heat": 0.2}),
            (STOPPED, 0.9, 0.04, {"mom20": 0.4}),
            (BREAK, 0.8, 0.03, {"mom20": 0.3}),
        ]
        for symbol, score, weight, contributions in signals:
            cur.execute(
                "INSERT INTO strategy_signal "
                "(strategy_id, trade_date, symbol, score, weight, reason_codes, "
                " factor_contributions, entry_date, entry_price, hit_summary) "
                "VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    T,
                    symbol,
                    score,
                    weight,
                    Jsonb(["mom20"]),
                    Jsonb(contributions),
                    T + timedelta(days=1),
                    10.0 if symbol == GOOD else (20.0 if symbol == STOPPED else 100.0),
                    Jsonb({"horizons": {"5": {"status": "hit"}}}),
                ),
            )
        cur.executemany(
            "INSERT INTO stock_status (symbol, trade_date, tradestatus, is_st, source) "
            "VALUES (%s, %s, %s, %s, %s)",
            [
                (GOOD, T, 1, 0, "baostock"),
                (STOPPED, T, 0, 1, "baostock"),
            ],
        )
        cur.execute(
            "INSERT INTO limit_pool (trade_date, symbol, pool_type, consec_boards, source) "
            "VALUES (%s, %s, 'zb', 1, 'akshare')",
            (T, BREAK),
        )
        cur.execute(
            "INSERT INTO top_traders "
            "(trade_date, symbol, reason, seat_name, buy_amount, sell_amount, net_amount, source) "
            "VALUES (%s, %s, '涨幅偏离', '机构专用', 120000000, 20000000, 100000000, 'akshare')",
            (T, GOOD),
        )
        cur.execute(
            "INSERT INTO corporate_event "
            "(symbol, ex_date, event_type, cash_per_share, share_ratio, announce_date, source) "
            "VALUES (%s, %s, 'cash_div', 0.5, 0, %s, 'akshare')",
            (GOOD, date(2026, 11, 10), date(2026, 10, 1)),
        )
        for source in ("akshare", "baostock"):
            cur.execute(
                "INSERT INTO corporate_event_source "
                "(symbol, ex_date, event_type, source, cash_per_share, share_ratio, announce_date) "
                "VALUES (%s, %s, 'cash_div', %s, 0.5, 0, %s)",
                (GOOD, date(2026, 11, 10), source, date(2026, 10, 1)),
            )
        for symbol in (STOPPED, BREAK):
            for source in ("akshare", "baostock"):
                cur.execute(
                    "INSERT INTO corporate_event_attempt "
                    "(symbol, source, status, event_rows, start_date, end_date, batch) "
                    "VALUES (%s, %s, 'empty', 0, %s, %s, 'ticket64')",
                    (symbol, source, date(2025, 1, 1), T),
                )
        cur.executemany(
            "INSERT INTO factor_registry (name, category, func_name, status) "
            "VALUES (%s, %s, %s, 'active')",
            [
                ("mom20", "tech", "quant.factor.factors.mom20"),
                ("sector_heat", "sector", "quant.factor.factors.sector_heat"),
            ],
        )
        news_rows = [
            (f"{symbol}-pre-1", "早间公告：经营正常", _at(9)),
            (f"{symbol}-pre-2", "机构调研纪要发布", _at(10)),
            (f"{symbol}-pre-3", "三季度订单增长", _at(11)),
            (f"{symbol}-post", "盘后突发消息（截止后）", _at(18)),
        ]
        for dedupe, title, published in news_rows:
            cur.execute(
                "INSERT INTO news_item "
                "(symbol, kind, provider, source, title, summary, url, published_at, dedupe_hash) "
                "VALUES (%s, 'news', 'serpapi', '测试媒体', %s, NULL, NULL, %s, %s)",
                (GOOD, title, published, dedupe),
            )
    payload = build_decision(conn, path, T, generated_at=STAMP)
    save_decision(conn, payload)
    return payload


def _pack(conn: psycopg.Connection, path: Path, **kwargs: Any):
    return build_evidence(conn, path, T, GOOD, **kwargs)


# ---------------------------------------------------------------- 录制响应体


def _recorded_response(content: str) -> str:
    """OpenAI 兼容 chat.completion 的完整报文形状（deepseek-chat）。"""
    return json.dumps(
        {
            "id": "chatcmpl-6f1c0e2b9a7d4c1e8b3a5d7f9c2e4a6b",
            "object": "chat.completion",
            "created": 1_764_000_000,
            "model": MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "logprobs": None,
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1280, "completion_tokens": 356, "total_tokens": 1636},
            "system_fingerprint": "fp_3a5770e1b4",
        },
        ensure_ascii=False,
    )


def _analysis_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "symbol": GOOD,
        "conclusion": "关注",
        "confidence": "medium",
        "trend": "多头",
        "levels": {"entry": 10.0, "stop": 7.9, "target": 14.2},
        "risks": [
            {
                "text": "新闻覆盖有限，信息不对称",
                "severity": "low",
                "evidence_ids": ["ev:status:is_st"],
            }
        ],
        "catalysts": [{"text": "龙虎榜净买入", "evidence_ids": ["ev:lhb:net"]}],
        "checklist": ["开盘高于 10.30 放弃追价"],
        "thesis": "价格站上均线且龙虎榜净买入，但新闻有限，谨慎关注。",
        "claims": [
            {"path": "trend", "value": "多头", "evidence_ids": ["ev:price:ma20"]},
            {"path": "levels.stop", "value": 7.9, "evidence_ids": ["ev:price:low20"]},
            {"path": "conclusion", "value": "关注", "evidence_ids": ["ev:signal:score"]},
            {"path": "catalysts[0]", "value": "龙虎榜净买入", "evidence_ids": ["ev:lhb:net"]},
        ],
        "missing": ["hit_summary"],
    }
    payload.update(overrides)
    return payload


def _transport_of(content: str) -> Callable[[dict[str, Any]], str]:
    return lambda body: _recorded_response(content)


def _analyst(
    conn: psycopg.Connection,
    transport: Callable[[dict[str, Any]], str],
    *,
    enabled: bool = True,
    max_symbols: int = 10,
) -> Analyst:
    return Analyst(
        conn=conn,
        settings=AnalystSettings(enabled=enabled, model=MODEL, max_symbols=max_symbols),
        client=ChatClient(api_key="test-key", model=MODEL, transport=transport),
    )


# ---------------------------------------------------------------- 证据包与提示词


def test_evidence_pit_and_prompt_only_contains_evidence(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    pack = _pack(pg, tmp_path)

    news_ids = {item.id for item in pack.items if item.kind == "news"}
    assert len(news_ids) == 3
    assert all("post" not in item.display for item in pack.items)
    assert "ev:news:4" not in news_ids
    assert any(item.kind == "price" for item in pack.items)
    assert any(item.kind == "signal" for item in pack.items)
    assert pack.evidence_hash and pack.cutoff == "2026-11-11T15:00:00+08:00"

    prompt = build_user_prompt(pack)
    for heading in (
        "## 1 市场环境",
        "## 2 个股行情与趋势",
        "## 3 因子与贡献",
        "## 4 公司事件",
        "## 5 新闻/公告（PIT 过滤后）",
        "## 6 历史胜率",
        "## 7 数据缺口与门禁",
        "## 8 输出 JSON schema",
    ):
        assert heading in prompt
    for item in pack.items:
        assert item.id in prompt
    assert "盘后突发消息（截止后）" not in prompt
    assert "早间公告：经营正常" in prompt
    assert "确定性基线" in prompt
    assert "禁止引用证据包之外" in SYSTEM_PROMPT


def test_claims_and_levels_require_evidence_ids() -> None:
    invalid = _analysis_payload()
    invalid["claims"][0]["evidence_ids"] = []
    with pytest.raises(ValidationError):
        Analysis.model_validate(invalid)

    negative = _analysis_payload()
    negative["levels"]["stop"] = -1
    with pytest.raises(ValidationError):
        Analysis.model_validate(negative)

    low_confidence = _analysis_payload(confidence="low", missing=["hit_summary", "news"])
    parsed = Analysis.model_validate(low_confidence)
    assert parsed.confidence == "low"
    assert parsed.missing


def test_evidence_truncation_budget_and_news_cap(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    full = _pack(pg, tmp_path)
    core = [item for item in full.items if item.kind not in {"news", "factor"}]
    budget = len(json.dumps([item.to_dict() for item in core], ensure_ascii=False)) + 10

    capped = _pack(pg, tmp_path, max_news=2)
    assert len([item for item in capped.items if item.kind == "news"]) == 2

    tight = _pack(pg, tmp_path, max_news=8, max_chars=budget)
    assert not [item for item in tight.items if item.kind in {"news", "factor"}]
    assert {item.id for item in core} <= {item.id for item in tight.items}


# ---------------------------------------------------------------- schema 重试与缓存


def test_schema_invalid_then_retry_once_succeeds(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    pack = _pack(pg, tmp_path)
    bodies: list[dict[str, Any]] = []

    def transport(body: dict[str, Any]) -> str:
        bodies.append(body)
        if len(bodies) == 1:
            return _recorded_response(json.dumps(_analysis_payload(claims=[]), ensure_ascii=False))
        return _recorded_response(json.dumps(_analysis_payload(), ensure_ascii=False))

    result = _analyst(pg, transport).analyze(pack)

    assert result.status == "ok"
    assert result.analysis is not None
    assert result.analysis["claims"]
    assert len(bodies) == 2
    retry_prompt = bodies[1]["messages"][1]["content"]
    assert "上一次输出不合法" in retry_prompt
    assert "claims" in retry_prompt
    assert result.prompt_tokens == 1280
    assert result.completion_tokens == 356


def test_schema_error_twice_falls_back_to_deterministic_card(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    pack = _pack(pg, tmp_path)
    calls: list[dict[str, Any]] = []

    def transport(body: dict[str, Any]) -> str:
        calls.append(body)
        return _recorded_response(json.dumps(_analysis_payload(claims=[]), ensure_ascii=False))

    result = _analyst(pg, transport).analyze(pack)

    assert len(calls) == 2
    assert result.status == "schema_error"
    assert result.display_status == "fallback"
    assert result.analysis is None
    assert result.fallback_card["symbol"] == GOOD
    assert result.error
    with pg.cursor() as cur:
        cur.execute("SELECT status, error FROM llm_analysis ORDER BY analysis_id DESC LIMIT 1")
        status, error = cur.fetchone()
    assert status == "schema_error"
    assert "claims" in error


def test_cache_hit_does_not_call_model_again(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    pack = _pack(pg, tmp_path)
    calls: list[dict[str, Any]] = []

    def first(body: dict[str, Any]) -> str:
        calls.append(body)
        return _recorded_response(json.dumps(_analysis_payload(), ensure_ascii=False))

    def should_not_call(body: dict[str, Any]) -> str:
        raise AssertionError("同 evidence_hash 不应再次调用模型")

    stored = _analyst(pg, first).analyze(pack)
    cached = _analyst(pg, should_not_call).analyze(pack)

    assert len(calls) == 1
    assert stored.status == "ok" and not stored.cached
    assert cached.status == "ok" and cached.cached
    assert cached.analysis_id == stored.analysis_id


def test_disabled_makes_zero_calls(pg, tmp_path, monkeypatch) -> None:
    _seed(pg, tmp_path)
    pack = _pack(pg, tmp_path)
    monkeypatch.setenv("QUANT_LLM_ANALYSIS_ENABLED", "0")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("QUANT_DEEPSEEK_API_KEY", raising=False)

    def should_not_call(body: dict[str, Any]) -> str:
        raise AssertionError("关闭时不得联网")

    analyst = _analyst(pg, should_not_call, enabled=False)
    assert not analyst.available
    result = analyst.analyze(pack)
    assert result.status == "disabled"
    assert result.analysis_id is None

    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM llm_analysis")
        assert cur.fetchone()[0] == 0


def test_run_for_date_limits_symbols_and_persists(pg, tmp_path) -> None:
    _seed(pg, tmp_path)

    def transport(body: dict[str, Any]) -> str:
        prompt = body["messages"][1]["content"]
        symbol = re.search(r"([0-9]{6}\.(?:SH|SZ)) @", prompt).group(1)
        payload = _analysis_payload(symbol=symbol)
        return _recorded_response(json.dumps(payload, ensure_ascii=False))

    result = _analyst(pg, transport, max_symbols=10).run_for_date(pg, tmp_path, T, limit=2)

    assert result["status"] == "ok"
    assert result["count"] == 2
    assert result["committed"] == 2
    assert [item["symbol"] for item in result["analyses"]] == [GOOD, STOPPED]
    with pg.cursor() as cur:
        cur.execute("SELECT count(*), count(*) FILTER (WHERE status = 'ok') FROM llm_analysis")
        assert cur.fetchone() == (2, 2)


# ---------------------------------------------------------------- 回主键验证


def _analysis_for_verify(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "trade_date": T.isoformat(),
        "symbol": GOOD,
        "conclusion": {
            "symbol": GOOD,
            "conclusion": "观望",
            "confidence": "low",
            "trend": "空头",
            "risks": [
                {"text": "突发利空", "severity": "medium", "evidence_ids": ["ev:news:999999"]},
                {
                    "text": "标的为 ST",
                    "severity": "high",
                    "evidence_ids": ["ev:status:is_st"],
                },
            ],
            "catalysts": [{"text": "龙虎榜净买入", "evidence_ids": ["ev:lhb:net"]}],
        },
        "claims": [
            {"path": "trend", "value": "空头", "evidence_ids": ["ev:price:ma20"]},
            {"path": "levels.stop", "value": 7.0, "evidence_ids": ["ev:price:low20"]},
            {"path": "levels.stop", "value": 7.9, "evidence_ids": ["ev:price:low20"]},
            {"path": "risks[0]", "value": "突发利空", "evidence_ids": ["ev:news:999999"]},
            {"path": "risks[1]", "value": "标的为 ST", "evidence_ids": ["ev:status:is_st"]},
            {"path": "catalysts[0]", "value": "龙虎榜净买入", "evidence_ids": ["ev:lhb:net"]},
            {"path": "unknown.path", "value": "x", "evidence_ids": ["ev:price:close"]},
            {"path": "conclusion", "value": "观望", "evidence_ids": ["ev:signal:score"]},
        ],
    }
    payload.update(overrides)
    return payload


def test_verification_finds_price_trend_and_missing_news(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    checks = verify_claims(pg, tmp_path, _analysis_for_verify())
    by_expected = {(item.claim_path, str(item.expected)): item for item in checks}

    trend = by_expected[("trend", "空头")]
    assert trend.verdict == "mismatch"
    assert trend.actual == "多头"

    wrong_stop = by_expected[("levels.stop", "7.0")]
    assert wrong_stop.verdict == "mismatch"
    assert wrong_stop.actual == pytest.approx(7.9)

    right_stop = by_expected[("levels.stop", "7.9")]
    assert right_stop.verdict == "pass"

    missing_news = by_expected[("risks[0]", "突发利空")]
    assert missing_news.verdict == "not_found"
    assert "news_id=999999" in (missing_news.detail or "")

    st_claim = by_expected[("risks[1]", "标的为 ST")]
    assert st_claim.verdict == "mismatch"
    assert st_claim.actual[0]["is_st"] == 0

    catalyst = by_expected[("catalysts[0]", "龙虎榜净买入")]
    assert catalyst.verdict == "pass"

    unknown = by_expected[("unknown.path", "x")]
    assert unknown.verdict == "unsupported"

    conclusion = by_expected[("conclusion", "观望")]
    assert conclusion.verdict == "mismatch"
    assert (conclusion.detail or "").startswith("advisory")


def _outcome_analysis(conclusion: str) -> dict[str, Any]:
    return {
        "trade_date": T.isoformat(),
        "symbol": GOOD,
        "conclusion": {"conclusion": conclusion},
        "claims": [],
    }


def test_outcome_hit_miss_flat_and_unavailable(pg, tmp_path) -> None:
    _future_daily(tmp_path, GOOD, closes={0: 10.0, 1: 10.1, 5: 9.8})

    focus = check_outcomes(pg, tmp_path, _outcome_analysis("关注"), horizons=(1, 5, 10))
    assert [item["verdict"] for item in focus] == ["hit", "miss", "flat"]
    assert focus[0]["realized_return"] == pytest.approx(0.01)
    assert focus[1]["realized_return"] == pytest.approx(-0.02)

    avoid = check_outcomes(pg, tmp_path, _outcome_analysis("回避"), horizons=(1, 5, 10))
    assert [item["verdict"] for item in avoid] == ["miss", "hit", "flat"]

    watch = check_outcomes(pg, tmp_path, _outcome_analysis("观望"), horizons=(1, 5))
    assert [item["verdict"] for item in watch] == ["flat", "flat"]

    beyond = check_outcomes(pg, tmp_path, _outcome_analysis("关注"), horizons=(1, 20))
    assert beyond[1]["verdict"] == "unavailable"

    other_day = _outcome_analysis("关注")
    other_day["trade_date"] = date(2027, 1, 4).isoformat()
    unavailable = check_outcomes(pg, tmp_path, other_day, horizons=(1, 5))
    assert [item["verdict"] for item in unavailable] == ["unavailable", "unavailable"]


# ---------------------------------------------------------------- 落库、API、CLI、链路


def _store(
    conn: psycopg.Connection,
    payload: dict[str, Any] | None,
    *,
    status: str = "ok",
    evidence_hash: str = "evidence-1",
) -> int:
    analysis_id = save_analysis(
        conn,
        trade_date=T,
        symbol=(payload or {}).get("symbol") or GOOD,
        model=MODEL,
        prompt_hash="prompt-1",
        evidence_hash=evidence_hash,
        status=status,
        payload=payload,
        error=None if status == "ok" else "schema invalid",
        latency_ms=120,
        prompt_tokens=1280,
        completion_tokens=356,
        code_version="ticket64-test",
    )
    conn.commit()
    return analysis_id


def test_api_lists_detail_checks_and_404(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    payload = _analysis_payload()
    analysis_id = _store(pg, payload, evidence_hash="api-evidence")
    checks = verify_claims(pg, tmp_path, _analysis_for_verify())
    save_claim_checks(pg, analysis_id, [item.to_dict() for item in checks[:2]])
    save_outcome_checks(
        pg,
        analysis_id,
        check_outcomes(pg, tmp_path, _analysis_for_verify(), horizons=(1,)),
    )
    pg.commit()

    def factory() -> psycopg.Connection:
        return psycopg.connect(get_settings().database_url, options=f"-c search_path={SCHEMA}")

    repo = PgRepository(tmp_path, connect_fn=factory)
    client = TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))

    listing = client.get(f"/api/llm/analysis/{T.isoformat()}")
    assert listing.status_code == 200
    rows = listing.json()
    assert len(rows) == 1
    assert rows[0]["symbol"] == GOOD
    assert rows[0]["status"] == "ok"
    assert len(rows[0]["claims"]) == len(payload["claims"])
    assert rows[0]["claim_checks"] == 2
    assert rows[0]["outcome_checks"] == 1

    detail = client.get(f"/api/llm/analysis/{T.isoformat()}/{GOOD}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["analysis_id"] == analysis_id
    assert len(body["checks"]["claims"]) == 2
    assert len(body["checks"]["outcomes"]) == 1

    checks_api = client.get(f"/api/llm/analyses/{analysis_id}/checks")
    assert checks_api.status_code == 200
    assert checks_api.json()["analysis"]["analysis_id"] == analysis_id
    assert len(checks_api.json()["claims"]) == 2

    assert client.get(f"/api/llm/analysis/{T.isoformat()}/{BREAK}").status_code == 404
    assert client.get("/api/llm/analyses/999999/checks").status_code == 404


def test_cli_exit_codes_and_mismatch_table(pg, tmp_path, monkeypatch, capsys) -> None:
    _seed(pg, tmp_path)

    @contextlib.contextmanager
    def _conn() -> Iterator[psycopg.Connection]:
        yield pg

    monkeypatch.setattr(verify_cli, "get_conn", _conn)
    monkeypatch.setenv("QUANT_LLM_VERIFY_THRESHOLD", "0.10")

    passing = _analysis_payload()
    passing["claims"] = [
        {"path": "trend", "value": "多头", "evidence_ids": ["ev:price:ma20"]},
        {"path": "levels.stop", "value": 7.9, "evidence_ids": ["ev:price:low20"]},
        {"path": "catalysts[0]", "value": "龙虎榜净买入", "evidence_ids": ["ev:lhb:net"]},
    ]
    _store(pg, passing, evidence_hash="cli-pass")

    code = verify_cli.main(["--date", T.isoformat(), "--symbol", GOOD, "--data-dir", str(tmp_path)])
    assert code == 0
    output = capsys.readouterr().out
    assert "退出码 0" in output
    assert "T+N 走势核对" in output

    failing = _analysis_payload()
    failing["claims"] = [
        {"path": "trend", "value": "空头", "evidence_ids": ["ev:price:ma20"]},
        {"path": "levels.stop", "value": 7.0, "evidence_ids": ["ev:price:low20"]},
        {"path": "risks[0]", "value": "利空", "evidence_ids": ["ev:news:999999"]},
    ]
    failing["risks"] = [{"text": "利空", "severity": "high", "evidence_ids": ["ev:news:999999"]}]
    _store(pg, failing, evidence_hash="cli-fail")

    code = verify_cli.main(["--date", T.isoformat(), "--symbol", GOOD, "--data-dir", str(tmp_path)])
    assert code == 2
    output = capsys.readouterr().out
    assert "不一致清单" in output
    assert "mismatch" in output
    assert "not_found" in output

    code = verify_cli.main(
        ["--date", (T + timedelta(days=1)).isoformat(), "--data-dir", str(tmp_path)]
    )
    assert code == 3
    assert "没有可验证" in capsys.readouterr().out


def test_pipeline_llm_step_skipped_when_disabled(pg, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QUANT_LLM_ANALYSIS_ENABLED", "0")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("QUANT_DEEPSEEK_API_KEY", raising=False)
    _seed(pg, tmp_path)

    backend = DefaultBackend(pg, tmp_path)
    detail = backend.llm_analysis(PipelineContext(trade_date=T, data_snapshot_date=T))

    assert detail["status"] == "disabled"
    assert detail["skipped"] is True
    assert detail["count"] == 0
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM llm_analysis")
        assert cur.fetchone()[0] == 0
