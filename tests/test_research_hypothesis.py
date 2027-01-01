"""票 108：假设登记、服务端判定、负结论入库与语义去重。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import psycopg
import pytest

from quant.core.config import get_settings
from quant.research_ai.hypothesis import (
    HypothesisError,
    Verdict,
    hypothesis_report,
    list_hypotheses,
    list_memory,
    register_from_payload,
    register_hypothesis,
    statement_similarity,
    verify_hypothesis,
)
from quant.research_ai.orchestrator import create_campaign

SCHEMA = "research_hypothesis_test"
TABLES = ("research_campaign", "research_hypothesis", "research_memory")
PROTOCOL = {"research_window": ["2024-01-02", "2024-06-28"], "seed": 42}
AST = {"op": "ts_mean", "args": [{"field": "turnover"}, 5]}
GOOD_OBSERVATION = {
    "n_samples": 120,
    "ic_median": 0.04,
    "ic_windows": {"research": 0.03, "select": 0.05},
    "layer_returns": [0.01, 0.02, 0.03],
}


def _factory():
    def connect() -> psycopg.Connection:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
        with conn.cursor() as cur:
            cur.execute(f"SET search_path TO {SCHEMA}")
        return conn

    return connect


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
        conn = _factory()()
        yield conn
    finally:
        with contextlib.suppress(Exception), admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        admin.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


@pytest.fixture
def campaign(pg: psycopg.Connection) -> dict[str, Any]:
    with pg.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
    campaign_id = create_campaign(
        pg, name="假设项目", goal="验证闭环", protocol=PROTOCOL, created_by="tester"
    )
    return {"conn": pg, "campaign_id": campaign_id}


def _register(
    ctx: dict[str, Any],
    *,
    statement: str,
    direction: str = "positive",
    falsify: dict[str, Any] | None = None,
    ic_range: list[float] | None = None,
    expression: dict[str, Any] | None = None,
) -> int:
    ref = register_hypothesis(
        ctx["conn"],
        campaign_id=int(ctx["campaign_id"]),
        statement=statement,
        expected_direction=direction,
        falsify_if=falsify or {"ic_median_max": 0.0},
        expected_ic_range=ic_range,
        canonical_expression=expression,
    )
    return ref.hypothesis_id


def _refute(ctx: dict[str, Any], hypothesis_id: int) -> None:
    verify_hypothesis(
        ctx["conn"], hypothesis_id, {"n_samples": 120, "ic_median": -0.02}, trial_id=None
    )


def test_verification_requires_registration(campaign: dict[str, Any]) -> None:
    with pytest.raises(HypothesisError) as excinfo:
        verify_hypothesis(campaign["conn"], 999999, GOOD_OBSERVATION)
    assert excinfo.value.code == "HYPOTHESIS_NOT_FOUND"


def test_supported_verdict_is_computed_and_memorized(campaign: dict[str, Any]) -> None:
    hypothesis_id = _register(
        campaign,
        statement="换手率上升后 5 日动量更强",
        ic_range=[0.02, 0.08],
        falsify={"ic_median_max": 0.0, "require_monotonic": True},
    )
    result = verify_hypothesis(campaign["conn"], hypothesis_id, GOOD_OBSERVATION)
    assert result.verdict is Verdict.SUPPORTED
    assert "方向" in result.reason
    assert result.memory_id > 0
    with campaign["conn"].cursor() as cur:
        cur.execute(
            "SELECT verdict FROM research_hypothesis WHERE hypothesis_id = %s", (hypothesis_id,)
        )
        assert cur.fetchone()[0] == "supported"
    memory = list_memory(campaign["conn"], int(campaign["campaign_id"]))
    assert len(memory) == 1
    assert memory[0]["evidence"]["verdict"] == "supported"
    with pytest.raises(HypothesisError) as excinfo:
        verify_hypothesis(campaign["conn"], hypothesis_id, GOOD_OBSERVATION)
    assert excinfo.value.code == "HYPOTHESIS_CLOSED"


def test_refuted_is_stored_with_reason(campaign: dict[str, Any]) -> None:
    hypothesis_id = _register(campaign, statement="低换手更强势")
    result = verify_hypothesis(
        campaign["conn"], hypothesis_id, {"n_samples": 120, "ic_median": -0.03}
    )
    assert result.verdict is Verdict.REFUTED
    assert "证伪条件" in result.reason
    memory = list_memory(campaign["conn"], int(campaign["campaign_id"]))
    assert memory[0]["evidence"]["reason"] == result.reason
    report = hypothesis_report(campaign["conn"], int(campaign["campaign_id"]))
    assert report["refuted"] == 1 and report["supported"] == 0
    assert report["refuted_hypotheses"][0]["reason"] == result.reason


def test_verdict_fields_are_server_only(campaign: dict[str, Any]) -> None:
    with pytest.raises(HypothesisError) as excinfo:
        register_from_payload(
            campaign["conn"],
            campaign_id=int(campaign["campaign_id"]),
            payload={
                "statement": "模型想自填判定",
                "expected_direction": "positive",
                "falsify_if": {"ic_median_max": 0},
                "verdict": "supported",
            },
        )
    assert excinfo.value.code == "VERDICT_FORBIDDEN"

    hypothesis_id = _register(campaign, statement="正常登记")
    with pytest.raises(HypothesisError) as excinfo:
        verify_hypothesis(
            campaign["conn"],
            hypothesis_id,
            {**GOOD_OBSERVATION, "verdict": "supported"},
        )
    assert excinfo.value.code == "VERDICT_FORBIDDEN"


def test_inconclusive_on_small_sample(campaign: dict[str, Any]) -> None:
    hypothesis_id = _register(campaign, statement="样本太少的假设")
    result = verify_hypothesis(
        campaign["conn"], hypothesis_id, {"n_samples": 10, "ic_median": 0.05}
    )
    assert result.verdict is Verdict.INCONCLUSIVE
    assert "样本不足" in result.reason


def test_two_refutations_block_equivalent_statement(campaign: dict[str, Any]) -> None:
    first = _register(campaign, statement="换手率上升后动量更强")
    _refute(campaign, first)
    second = _register(campaign, statement="换手率 上升后，动量更强。")
    assert statement_similarity("换手率上升后动量更强", "换手率 上升后，动量更强。") > 0.85
    _refute(campaign, second)
    with pytest.raises(HypothesisError) as excinfo:
        _register(campaign, statement="换手率上升后，动量更强！")
    assert excinfo.value.code == "HYPOTHESIS_REFUTED"
    assert len(excinfo.value.detail["refuted_hypothesis_ids"]) == 2


def test_two_refutations_block_equivalent_expression(campaign: dict[str, Any]) -> None:
    first = _register(
        campaign, statement="表达式假设一", expression=AST, falsify={"ic_median_min": 1.0}
    )
    _refute(campaign, first)
    second = _register(
        campaign, statement="完全不同的表述", expression=AST, falsify={"ic_median_min": 1.0}
    )
    _refute(campaign, second)
    with pytest.raises(HypothesisError) as excinfo:
        _register(campaign, statement="又一表述", expression=AST)
    assert excinfo.value.code == "HYPOTHESIS_REFUTED"


def test_visible_as_of_filters_future_conclusions(campaign: dict[str, Any]) -> None:
    hypothesis_id = _register(campaign, statement="时间截面假设")
    today = date.today()
    result = verify_hypothesis(
        campaign["conn"],
        hypothesis_id,
        GOOD_OBSERVATION,
        valid_from=today,
        visible_as_of=today,
    )
    assert result.verdict is Verdict.SUPPORTED
    campaign_id = int(campaign["campaign_id"])
    assert list_memory(campaign["conn"], campaign_id, as_of=today - timedelta(days=1)) == []
    assert len(list_memory(campaign["conn"], campaign_id, as_of=today)) == 1
    assert (
        list_hypotheses(campaign["conn"], campaign_id, visible_as_of=today - timedelta(days=1))
        == []
    )
    rows = list_hypotheses(campaign["conn"], campaign_id, visible_as_of=today)
    assert rows[0]["verdict"] == "supported"
    report = hypothesis_report(campaign["conn"], campaign_id)
    assert report["supported"] == 1 and report["pending"] == 0


def test_report_splits_three_verdicts(campaign: dict[str, Any]) -> None:
    supported = _register(
        campaign,
        statement="被支持的假设",
        ic_range=[0.02, 0.08],
        falsify={"ic_median_max": 0.0, "require_monotonic": True},
    )
    verify_hypothesis(campaign["conn"], supported, GOOD_OBSERVATION)
    refuted = _register(campaign, statement="被否定的假设")
    _refute(campaign, refuted)
    inconclusive = _register(campaign, statement="没有结论的假设")
    verify_hypothesis(campaign["conn"], inconclusive, {"n_samples": 5, "ic_median": 0.01})
    _register(campaign, statement="尚未验证的假设")
    report = hypothesis_report(campaign["conn"], int(campaign["campaign_id"]))
    assert (report["supported"], report["refuted"], report["inconclusive"], report["pending"]) == (
        1,
        1,
        1,
        1,
    )
    assert report["n_hypotheses"] == 4


def test_malformed_expression_keeps_structured_error():
    from quant.research_ai.hypothesis import _canonical_expression

    with pytest.raises(HypothesisError) as caught:
        _canonical_expression("{")
    assert caught.value.code == "SCHEMA_INVALID"
    assert caught.value.detail["field"] == "canonical_expression"
