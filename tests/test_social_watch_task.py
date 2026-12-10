"""任务中心「博主发言监听」：参数归一与执行终态。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from quant.tasks import social_watch as task


class _FakeTaskService:
    def __init__(self) -> None:
        self.progress_calls: list[tuple[int, int | None, str]] = []
        self.succeeded: dict[str, Any] | None = None
        self.failed: tuple[str, dict[str, Any]] | None = None
        self.succeeded_message: str | None = None

    def progress(
        self, task_id: int, current: int, *, total: int | None = None, message: str = ""
    ) -> None:
        self.progress_calls.append((current, total, message))

    def succeed(self, task_id: int, payload: Any = None) -> None:
        if isinstance(payload, str):
            self.succeeded_message = payload
            self.succeeded = {}
        else:
            self.succeeded = payload or {}

    def fail(self, task_id: int, error: str, payload: dict[str, Any] | None = None) -> None:
        self.failed = (error, payload or {})


class _FakeConn:
    def __init__(self) -> None:
        self.committed = False
        self.closed = False

    def commit(self) -> None:
        self.committed = True

    def close(self) -> None:
        self.closed = True


def _report(*, ok: int = 1, empty: int = 0, failed: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        biz_date=date(2026, 11, 29),
        authors=ok + empty + failed,
        ok=ok,
        empty=empty,
        failed=failed,
        skipped=0,
        blocked=0,
        baseline=0,
        new_items=1,
        inserted=1,
        notified=1,
        to_dict=lambda: {"authors": ok + empty + failed, "new_items": 1},
    )


def test_normalize_defaults() -> None:
    params = task.normalize_social_watch_params({})
    assert params["trade_date"] == date.today().isoformat()
    assert params["platforms"] == ["taoguba", "ths"]
    assert params["author_ids"] == []
    assert params["pages"] == 1
    assert params["lookback_days"] == 3
    assert params["notify"] is True
    assert params["dry_run"] is False


def test_normalize_accepts_strings() -> None:
    params = task.normalize_social_watch_params(
        {
            "trade_date": "2026-11-29",
            "platforms": "taoguba,ths",
            "author_ids": "14555170,819295397",
            "pages": 2,
            "lookback_days": 7,
            "notify": False,
        }
    )
    assert params["platforms"] == ["taoguba", "ths"]
    assert params["author_ids"] == ["14555170", "819295397"]
    assert params["pages"] == 2
    assert params["notify"] is False


@pytest.mark.parametrize(
    "params",
    [
        {"trade_date": "2026/11/29"},
        {"platforms": []},
        {"platforms": ["weibo"]},
        {"author_ids": {}},
        {"pages": 0},
        {"pages": 6},
        {"lookback_days": 0},
        {"lookback_days": 31},
    ],
)
def test_normalize_rejects_bad_params(params: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        task.normalize_social_watch_params(params)


def test_execute_marks_success(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeTaskService()
    conn = _FakeConn()
    monkeypatch.setattr(task, "build_providers", lambda *_a, **_k: [object()])
    monkeypatch.setattr(
        task,
        "load_watches",
        lambda *_a, **_k: [
            {
                "platform": "taoguba",
                "author_id": "14555170",
                "author_name": "我叫江哥",
                "profile_url": "",
                "baseline_at": None,
            }
        ],
    )
    monkeypatch.setattr(task, "run_social_watch", lambda *_a, **_k: _report())
    router = SimpleNamespace(send=lambda message: SimpleNamespace(ok=True))

    task.execute_social_watch(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: conn,  # type: ignore[return-value]
        params={"trade_date": "2026-11-29", "platforms": ["taoguba"]},
        notify_factory=lambda *_a, **_k: router,
    )

    assert service.failed is None
    assert service.succeeded is not None
    assert service.succeeded["report"]["new_items"] == 1
    assert conn.committed is True
    assert conn.closed is True


def test_execute_empty_watch_list_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeTaskService()
    conn = _FakeConn()
    monkeypatch.setattr(task, "build_providers", lambda *_a, **_k: [object()])
    monkeypatch.setattr(task, "load_watches", lambda *_a, **_k: [])

    task.execute_social_watch(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: conn,  # type: ignore[return-value]
        params={"trade_date": "2026-11-29"},
    )

    assert service.failed is None
    assert service.succeeded is not None
    assert service.succeeded["hint"] == "监听名单为空"
    assert service.succeeded["report"] == {"authors": 0}
    assert conn.closed is True


def test_execute_fails_when_most_authors_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeTaskService()
    conn = _FakeConn()
    monkeypatch.setattr(task, "build_providers", lambda *_a, **_k: [object()])
    monkeypatch.setattr(
        task,
        "load_watches",
        lambda *_a, **_k: [
            {"platform": "taoguba", "author_id": "1", "author_name": "", "profile_url": ""}
        ],
    )
    monkeypatch.setattr(task, "run_social_watch", lambda *_a, **_k: _report(ok=0, failed=1))

    task.execute_social_watch(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: conn,  # type: ignore[return-value]
        params={"trade_date": "2026-11-29", "notify": False},
    )

    assert service.succeeded is None
    assert service.failed is not None
    assert "失败占比" in service.failed[0]
