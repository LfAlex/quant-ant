"""策略 walk-forward 复验（P2-9）：折叠窗口、汇总判定、落库与 API。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.backtest.walk_forward import (
    Fold,
    WalkForwardSettings,
    build_folds,
    finish_run,
    get_run,
    insert_run,
    list_runs,
    summarize,
)
from quant.core.config import get_settings
from quant.strategy.config import FactorWeight, StrategyConfig
from quant.tasks.walk_forward import normalize_walk_forward_params

SCHEMA = "walk_forward_test"
TABLES = (
    "strategy_config",
    "strategy_walk_forward",
    "task_definition",
    "task_run",
    "task_log",
    "task_work_item",
    "task_run_dependency",
)
SETTINGS = WalkForwardSettings()
ANCHOR = date(2026, 11, 27)


def _connect_with_search_path(url: str):
    def factory() -> psycopg.Connection:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
        with conn.cursor() as cur:
            cur.execute(f"SET search_path TO {SCHEMA}")
        return conn

    return factory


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
        conn = _connect_with_search_path(get_settings().database_url)()
        yield conn
    finally:
        with contextlib.suppress(Exception), admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        admin.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


@pytest.fixture
def clean(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "TRUNCATE task_definition, task_run_dependency, task_run, task_log, "
            "task_work_item, strategy_walk_forward, strategy_config "
            "RESTART IDENTITY CASCADE"
        )


# ---- 折叠窗口 ----


def test_build_folds_covers_contiguous_quarters():
    folds = build_folds(ANCHOR, SETTINGS)
    assert [fold.index for fold in folds] == [1, 2, 3, 4]
    assert folds[-1].test_end == ANCHOR
    assert folds[0].test_start == date(2025, 11, 28)
    assert folds[0].test_end == date(2026, 2, 27)
    for previous, current in zip(folds, folds[1:], strict=False):
        assert current.test_start == previous.test_end + timedelta(days=1)
        assert current.train_end == current.test_start - timedelta(days=1)
        assert current.train_start < current.train_end
    assert all(fold.train_start < fold.train_end for fold in folds)


def test_fold_to_dict_uses_iso_ranges():
    fold = Fold(2, date(2025, 5, 28), date(2025, 11, 27), date(2025, 11, 28), date(2026, 2, 27))
    assert fold.to_dict() == {
        "index": 2,
        "train_range": ["2025-05-28", "2025-11-27"],
        "test_range": ["2025-11-28", "2026-02-27"],
    }


def test_settings_reject_out_of_range():
    with pytest.raises(ValueError):
        WalkForwardSettings(folds=0)
    with pytest.raises(ValueError):
        WalkForwardSettings(rebalance="yearly")


# ---- 参数归一化 ----


def test_normalize_defaults_to_all_active():
    normalized = normalize_walk_forward_params({})
    assert normalized == {
        "strategy_id": None,
        "all_active": True,
        "folds": 4,
        "train_months": 6,
        "test_months": 3,
        "rebalance": "monthly",
    }


def test_normalize_rejects_conflicting_target():
    with pytest.raises(ValueError):
        normalize_walk_forward_params({"strategy_id": 3, "all_active": True})
    with pytest.raises(ValueError):
        normalize_walk_forward_params({"strategy_id": -1})
    with pytest.raises(ValueError):
        normalize_walk_forward_params({"folds": "four"})


# ---- 汇总判定 ----


def _record(
    index: int,
    *,
    train_sharpe: float = 1.2,
    test_sharpe: float = 0.8,
    test_return: float = 0.02,
    fills: int = 5,
) -> dict:
    def metrics(total: float, sharpe: float) -> dict:
        return {
            "total_return": total,
            "annualized_return": total,
            "sharpe": sharpe,
            "max_drawdown": -0.05,
            "fills": fills,
            "n_trades": fills,
            "n_signals": fills + 1,
        }

    return {
        "index": index,
        "train_range": ["2025-01-01", "2025-06-30"],
        "test_range": ["2025-07-01", "2025-09-30"],
        "train": metrics(0.1, train_sharpe),
        "test": metrics(test_return, test_sharpe),
    }


def _summarize(records: list[dict], returns: list[float]) -> dict:
    return summarize(
        records,
        [pd.Series(returns)],
        settings=SETTINGS,
        anchor=ANCHOR,
        window_start=date(2025, 5, 28),
        risk_free_rate=0.03,
    )


def test_summarize_pass_when_oos_is_healthy():
    records = [_record(index) for index in range(1, 5)]
    summary = _summarize(records, [0.001, 0.002, -0.0005, 0.0015] * 10)
    assert summary["verdict"] == "pass"
    assert summary["positive_rate"] == 1.0
    assert summary["oos_sharpe"] > 0
    assert summary["sharpe_decay"] == pytest.approx(0.4)


def test_summarize_fails_when_oos_sharpe_too_negative():
    records = [_record(index, test_sharpe=-2.0, test_return=-0.05) for index in range(1, 5)]
    summary = _summarize(records, [-0.002, -0.003] * 20)
    assert summary["verdict"] == "fail"
    assert any("夏普" in reason for reason in summary["reasons"])


def test_summarize_fails_when_most_quarters_negative():
    records = [
        _record(1, test_return=0.05),
        _record(2, test_return=-0.01),
        _record(3, test_return=-0.01),
        _record(4, test_return=-0.01),
    ]
    summary = _summarize(records, [0.0004] * 20 + [-0.0003] * 20)
    assert summary["verdict"] == "fail"
    assert any("样本外为正" in reason for reason in summary["reasons"])


def test_summarize_warns_on_sharpe_decay():
    records = [_record(index, train_sharpe=2.0, test_sharpe=0.2) for index in range(1, 5)]
    summary = _summarize(records, [0.001, 0.002, -0.0005, 0.0015] * 10)
    assert summary["verdict"] == "warn"
    assert any("衰减" in reason for reason in summary["reasons"])


def test_summarize_fails_without_oos_fills():
    records = [_record(index, fills=0) for index in range(1, 5)]
    summary = _summarize(records, [0.001] * 10)
    assert summary["verdict"] == "fail"
    assert any("样本外没有成交" in reason for reason in summary["reasons"])


def test_summarize_empty_records_is_fail():
    summary = summarize(
        [],
        [],
        settings=SETTINGS,
        anchor=ANCHOR,
        window_start=ANCHOR,
        risk_free_rate=0.03,
    )
    assert summary["verdict"] == "fail"


# ---- 落库与 API ----


def _seed(pg: psycopg.Connection) -> int:
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status) "
            "VALUES ('复验样例', 1, %s, '{}'::jsonb, 'active') RETURNING strategy_id",
            (
                Jsonb(
                    StrategyConfig(
                        name="复验样例",
                        factors=[FactorWeight(name="momentum_20", weight=1.0)],
                    ).to_dict()
                ),
            ),
        )
        return int(cur.fetchone()[0])


def test_storage_roundtrip(pg: psycopg.Connection, clean: None):
    strategy_id = _seed(pg)
    first = insert_run(
        pg,
        strategy_id=strategy_id,
        strategy_name="复验样例",
        params={"anchor": ANCHOR.isoformat(), "folds": 4},
    )
    second = insert_run(pg, strategy_id=strategy_id, strategy_name="复验样例", params={})
    finish_run(
        pg,
        second,
        status="done",
        folds=[{"index": 1, "train_range": ["a", "b"], "test_range": ["c", "d"]}],
        summary={"verdict": "pass", "oos_sharpe": 0.9},
    )

    runs = list_runs(pg, strategy_id=strategy_id)
    assert [run["wf_id"] for run in runs] == [second, first]
    assert runs[0]["status"] == "done"
    assert runs[1]["status"] == "running"
    assert runs[0]["summary"]["verdict"] == "pass"

    detail = get_run(pg, second)
    assert detail is not None
    assert detail["folds"][0]["index"] == 1
    assert get_run(pg, 999999) is None


def test_api_lists_and_triggers(pg: psycopg.Connection, clean: None):
    strategy_id = _seed(pg)
    wf_id = insert_run(pg, strategy_id=strategy_id, strategy_name="复验样例", params={})
    finish_run(pg, wf_id, status="done", folds=[], summary={"verdict": "warn"})

    repo = PgRepository(connect_fn=_connect_with_search_path(get_settings().database_url))
    client = TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))

    listed = client.get("/api/strategy/walk-forward", params={"strategy_id": strategy_id})
    assert listed.status_code == 200
    items = listed.json()
    assert items[0]["wf_id"] == wf_id
    assert items[0]["summary"]["verdict"] == "warn"
    assert items[0]["folds"] == []

    detail = client.get(f"/api/strategy/walk-forward/{wf_id}")
    assert detail.status_code == 200
    assert client.get("/api/strategy/walk-forward/999999").status_code == 404

    triggered = client.post(f"/api/strategies/{strategy_id}/walk-forward")
    assert triggered.status_code == 202, triggered.text
    body = triggered.json()
    assert body["kind"] == "walk_forward"
    assert body["params"]["strategy_id"] == strategy_id
    assert body["params"]["all_active"] is False

    assert client.post("/api/strategies/999999/walk-forward").status_code == 404
