"""任务中心「社区舆情采集」回归：参数归一、执行终态、失败判定。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from quant.tasks import social_ingest as task


class _FakeTaskService:
    def __init__(self) -> None:
        self.progress_calls: list[tuple[int, int | None, str]] = []
        self.succeeded: dict[str, Any] | None = None
        self.failed: tuple[str, dict[str, Any]] | None = None

    def progress(
        self, task_id: int, current: int, *, total: int | None = None, message: str = ""
    ) -> None:
        self.progress_calls.append((current, total, message))

    def succeed(self, task_id: int, payload: dict[str, Any] | None = None) -> None:
        self.succeeded = payload or {}

    def fail(self, task_id: int, error: str, payload: dict[str, Any] | None = None) -> None:
        self.failed = (error, payload or {})


class _FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        pass

    def execute(self, *_args) -> None:
        pass

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class _FakeConn:
    def __init__(self) -> None:
        self.committed = False
        self.closed = False

    def cursor(self):
        return _FakeCursor()

    def commit(self) -> None:
        self.committed = True

    def close(self) -> None:
        self.closed = True


def _report(*, ok: int = 1, empty: int = 0, failed: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        biz_date=date(2026, 11, 27),
        symbols=1,
        ok=ok,
        empty=empty,
        failed=failed,
        skipped=0,
        inserted=2,
        comments=0,
        topics=0,
        blocked=0,
        to_dict=lambda: {"biz_date": "2026-11-27", "ok": ok},
    )


def _patch_universe(monkeypatch: pytest.MonkeyPatch, symbols: list[str]) -> None:
    monkeypatch.setattr(
        task, "collect_social_candidates", lambda *_a, **_k: {"limit_pool": list(symbols)}
    )
    monkeypatch.setattr(
        task,
        "sync_social_universe",
        lambda *_a, **_k: {
            "symbols": list(symbols),
            "selected": len(symbols),
            "retained": 0,
            "removed": 0,
            "keep_days": 10,
            "cutoff": None,
        },
    )


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        task,
        "get_settings",
        lambda: SimpleNamespace(
            social_platforms=["taoguba"], data_dir="data", social_ths_api_url=None
        ),
    )


def test_normalize_defaults(settings: None) -> None:
    p = task.normalize_social_params({})
    assert p["trade_date"] == date.today().isoformat()
    assert p["platforms"] == ["taoguba"]
    assert p["symbols"] == []
    assert p["symbols_limit"] == 0  # 0 = 不限量，复盘/自选/热榜全量采集
    assert p["pages"] == 3
    assert p["lookback_days"] == 3
    assert p["universe_keep_days"] == 10
    assert p["resume"] is True
    assert p["dry_run"] is False


def test_normalize_accepts_explicit_symbols_and_platform_string(settings: None) -> None:
    p = task.normalize_social_params(
        {
            "trade_date": "2026-11-27",
            "platforms": "taoguba",
            "symbols": ["000001.sz", "600519.SH", "000001.SZ"],
            "pages": 1,
        }
    )
    assert p["platforms"] == ["taoguba"]
    assert p["symbols"] == ["000001.SZ", "600519.SH"]
    assert p["pages"] == 1


@pytest.mark.parametrize(
    "params",
    [
        {"trade_date": "2026/11/27"},
        {"platforms": []},
        {"platforms": ["unknown"]},
        {"symbols": ["bad-code"]},
        {"symbols": ["000001.US"]},
        {"symbols_limit": -1},
        {"symbols_limit": 1001},
        {"pages": 11},
        {"lookback_days": 0},
        {"lookback_days": "abc"},
        {"universe_keep_days": 0},
        {"universe_keep_days": 61},
    ],
)
def test_normalize_rejects_bad_params(settings: None, params: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        task.normalize_social_params(params)


def test_execute_marks_success(monkeypatch: pytest.MonkeyPatch, settings: None) -> None:
    service = _FakeTaskService()
    conn = _FakeConn()
    monkeypatch.setattr(task, "build_providers", lambda _s, *, names: [object()])
    _patch_universe(monkeypatch, ["000001.SZ"])
    monkeypatch.setattr(task, "run_social_discover", lambda *_a, **_k: _report())

    task.execute_social_ingest(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: conn,  # type: ignore[return-value]
        params={
            "trade_date": "2026-11-27",
            "platforms": ["taoguba"],
            "include_rank": False,
            "include_stocks": False,
        },
    )

    assert service.failed is None
    assert service.succeeded is not None
    assert service.succeeded["platforms"] == ["taoguba"]
    assert service.succeeded["report"]["ok"] == 1
    assert conn.committed is True
    assert conn.closed is True


def test_execute_keeps_empty_as_success(monkeypatch: pytest.MonkeyPatch, settings: None) -> None:
    """empty 是抓过且确认没新帖，不能当失败，否则每晚都会被判红。"""
    service = _FakeTaskService()
    monkeypatch.setattr(task, "build_providers", lambda _s, *, names: [object()])
    _patch_universe(monkeypatch, ["000001.SZ"])
    monkeypatch.setattr(task, "run_social_discover", lambda *_a, **_k: _report(ok=0, empty=5))

    task.execute_social_ingest(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: _FakeConn(),  # type: ignore[return-value]
        params={
            "trade_date": "2026-11-27",
            "platforms": ["taoguba"],
            "include_rank": False,
            "include_stocks": False,
        },
    )

    assert service.succeeded is not None
    assert service.failed is None


def test_execute_fails_when_real_failures_dominate(
    monkeypatch: pytest.MonkeyPatch, settings: None
) -> None:
    service = _FakeTaskService()
    monkeypatch.setattr(task, "build_providers", lambda _s, *, names: [object()])
    _patch_universe(monkeypatch, ["000001.SZ"])
    monkeypatch.setattr(
        task, "run_social_discover", lambda *_a, **_k: _report(ok=1, empty=0, failed=4)
    )

    task.execute_social_ingest(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: _FakeConn(),  # type: ignore[return-value]
        params={
            "trade_date": "2026-11-27",
            "platforms": ["taoguba"],
            "include_rank": False,
            "include_stocks": False,
        },
    )

    assert service.succeeded is None
    assert service.failed is not None
    assert "真实失败占比" in service.failed[0]


def test_execute_fails_without_provider(monkeypatch: pytest.MonkeyPatch, settings: None) -> None:
    service = _FakeTaskService()
    monkeypatch.setattr(task, "build_providers", lambda _s, *, names: [])

    task.execute_social_ingest(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: _FakeConn(),  # type: ignore[return-value]
        params={
            "trade_date": "2026-11-27",
            "platforms": ["taoguba"],
            "include_rank": False,
            "include_stocks": False,
        },
    )

    assert service.failed is not None
    assert "全部不可用" in service.failed[0]


def test_execute_ranks_first_then_builds_universe(
    monkeypatch: pytest.MonkeyPatch, settings: None
) -> None:
    """人气榜先入库，选股宇宙才能包含当天新上榜个股。"""
    service = _FakeTaskService()
    conn = _FakeConn()
    order: list[str] = []
    captured: dict[str, Any] = {}

    def fake_rank(_conn, _providers, **kwargs):
        order.append("rank")
        return SimpleNamespace(
            ok=2, boards=4, rows=120, to_dict=lambda: {"ok": 2, "boards": 4, "rows": 120}
        )

    def fake_candidates(_conn, _trade_date, **kwargs):
        order.append("candidates")
        captured["rank_platforms"] = kwargs["rank_platforms"]
        return {"limit_pool": ["300750.SZ"]}

    def fake_sync(_conn, _trade_date, candidates, **kwargs):
        order.append("sync")
        captured["candidates"] = candidates
        captured["keep_days"] = kwargs["keep_days"]
        return {
            "symbols": ["300750.SZ"],
            "selected": 1,
            "retained": 0,
            "removed": 0,
            "keep_days": kwargs["keep_days"],
            "cutoff": "2026-11-16",
        }

    def fake_discover(_conn, _providers, **kwargs):
        order.append("discover")
        captured["symbols"] = list(kwargs["symbols"])
        return _report()

    monkeypatch.setattr(task, "build_providers", lambda _s, *, names: [object()])
    monkeypatch.setattr(task, "run_social_stock_rank", fake_rank)
    monkeypatch.setattr(task, "collect_social_candidates", fake_candidates)
    monkeypatch.setattr(task, "sync_social_universe", fake_sync)
    monkeypatch.setattr(task, "resolve_symbol_pool", lambda *_a, **_k: pytest.fail("不该走兜底"))
    monkeypatch.setattr(task, "run_social_discover", fake_discover)

    task.execute_social_ingest(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: conn,  # type: ignore[return-value]
        params={"trade_date": "2026-11-27", "platforms": ["taoguba"], "include_stocks": False},
    )

    assert order == ["rank", "candidates", "sync", "discover"]
    assert captured["symbols"] == ["300750.SZ"]
    assert captured["candidates"] == {"limit_pool": ["300750.SZ"]}
    assert captured["keep_days"] == 10
    assert set(captured["rank_platforms"]) == {"taoguba", "ths"}
    assert service.failed is None
    assert service.succeeded["rank_report"]["ok"] == 2
    assert service.succeeded["universe_report"]["selected"] == 1


def test_execute_falls_back_to_amount_pool_when_universe_empty(
    monkeypatch: pytest.MonkeyPatch, settings: None
) -> None:
    service = _FakeTaskService()
    captured: dict[str, Any] = {}

    monkeypatch.setattr(task, "build_providers", lambda _s, *, names: [object()])
    monkeypatch.setattr(task, "collect_social_candidates", lambda *_a, **_k: {})
    monkeypatch.setattr(
        task,
        "sync_social_universe",
        lambda *_a, **_k: {
            "symbols": [],
            "selected": 0,
            "retained": 0,
            "removed": 0,
            "keep_days": 10,
            "cutoff": None,
        },
    )
    monkeypatch.setattr(task, "resolve_symbol_pool", lambda *_a, **_k: ["600519.SH"])

    def fake_discover(_conn, _providers, **kwargs):
        captured["symbols"] = list(kwargs["symbols"])
        return _report()

    monkeypatch.setattr(task, "run_social_discover", fake_discover)

    task.execute_social_ingest(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: _FakeConn(),  # type: ignore[return-value]
        params={
            "trade_date": "2026-11-27",
            "platforms": ["taoguba"],
            "include_rank": False,
            "include_stocks": False,
        },
    )

    assert captured["symbols"] == ["600519.SH"]
    assert service.succeeded is not None


def test_rank_platforms_default_to_all_providers(settings: None) -> None:
    """讨论采集只配淘股吧时，人气榜仍应覆盖同花顺。"""
    params = task.normalize_social_params({"platforms": ["taoguba"]})
    assert params["rank_platforms"] == ["taoguba", "ths"]
    assert set(params["rank_boards"]) == {"popular_1h", "popular_24h", "hot_hour", "hot_day"}


def test_stock_lookback_defaults_to_thirty_days(settings: None) -> None:
    params = task.normalize_social_params({"platforms": ["taoguba"]})
    assert params["stock_lookback_days"] == 30
