"""复盘归因缓存优化测试：结果级缓存、日线截面共享与失效。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from typing import Any

import pandas as pd
import pytest

import quant.api.repository as repository
import quant.market_review as market_review
from quant.api.repository import PgRepository
from quant.api.review_cache import (
    cache_size,
    invalidate_review_cache,
    review_cached,
    review_version,
)

DAY = date(2026, 10, 30)
WIDE_START = DAY.fromordinal(DAY.toordinal() - 45)


@pytest.fixture(autouse=True)
def _clean_cache() -> None:
    invalidate_review_cache()
    yield
    invalidate_review_cache()


def test_review_cached_reuses_payload_for_same_version() -> None:
    calls: list[int] = []

    def produce() -> dict[str, Any]:
        calls.append(1)
        return {"value": len(calls)}

    first = review_cached("limit_up", DAY, "v1", produce)
    second = review_cached("limit_up", DAY, "v1", produce)
    assert first is second
    assert len(calls) == 1
    assert cache_size() == 1


def test_review_cached_version_change_invalidates_and_prunes_old_entry() -> None:
    calls: list[str] = []
    first = review_cached("top_traders", DAY, "v1", lambda: (calls.append("v1"), {"v": 1})[1])
    second = review_cached("top_traders", DAY, "v2", lambda: (calls.append("v2"), {"v": 2})[1])
    assert first["v"] == 1
    assert second["v"] == 2
    assert calls == ["v1", "v2"]
    # 同 (kind, date) 的旧版本条目已被清理，不会无限堆积
    assert cache_size() == 1
    assert review_cached("top_traders", DAY, "v2", lambda: {"v": 99})["v"] == 2


def test_invalidate_review_cache_clears_both_layers() -> None:
    review_cached("volume", DAY, "v1", lambda: {"value": 1})
    market_review._FRAME_CACHE[("x", DAY, DAY)] = (0.0, pd.DataFrame())
    assert invalidate_review_cache() >= 1
    assert cache_size() == 0
    assert market_review._FRAME_CACHE == {}


class _VersionCursor:
    def __init__(self, value: Any) -> None:
        self.value = value
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _VersionCursor:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        self._rows = [(self.value,)] if self.value is not None else []

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None


class _VersionConn:
    def __init__(self, value: Any = "2026-10-30 20:00:00+08") -> None:
        self.value = value
        self.rollbacks = 0

    def cursor(self) -> _VersionCursor:
        return _VersionCursor(self.value)

    def rollback(self) -> None:
        self.rollbacks += 1

    def commit(self) -> None:
        pass

    def close(self) -> None:
        pass


def test_review_version_reads_coverage_timestamp() -> None:
    assert review_version(_VersionConn(), DAY) == "2026-10-30 20:00:00+08"
    assert review_version(_VersionConn(None), DAY) == ""


def test_review_version_degrades_when_coverage_unavailable() -> None:
    class _BrokenConn:
        def cursor(self) -> Any:
            raise RuntimeError("table missing")

        def rollback(self) -> None:
            pass

    assert review_version(_BrokenConn(), DAY) == ""


def test_load_recent_daily_reuses_wider_cached_window(tmp_path, monkeypatch) -> None:
    """核心优化：volume 的宽窗口与 sentiment 的窄窗口共用一次 Parquet 扫描。"""
    calls: list[tuple[date, date]] = []

    def fake_scan(root, start: date, end: date) -> pd.DataFrame:
        calls.append((start, end))
        return pd.DataFrame({"date": [DAY], "volume": [1000.0], "amount": [1e8]})

    monkeypatch.setattr(market_review, "_scan_daily", fake_scan)
    wide = market_review.load_recent_daily(tmp_path, WIDE_START, DAY)
    narrow = market_review.load_recent_daily(tmp_path, DAY, DAY)
    assert len(calls) == 1, "窄窗口应命中宽窗口缓存切片，不应再次扫盘"
    assert len(wide) == 1
    assert len(narrow) == 1
    assert list(narrow["date"]) == [DAY]


def test_review_window_frame_cuts_to_requested_range(tmp_path, monkeypatch) -> None:
    frame = pd.DataFrame(
        {
            "date": [DAY.fromordinal(DAY.toordinal() - 10), DAY],
            "volume": [1.0, 2.0],
            "amount": [10.0, 20.0],
        }
    )
    monkeypatch.setattr(market_review, "_scan_daily", lambda root, start, end: frame)
    sliced = market_review._review_window_frame(tmp_path, DAY, DAY)
    assert len(sliced) == 1
    assert float(sliced.iloc[0]["volume"]) == 2.0


def test_pg_repository_review_methods_use_result_cache(tmp_path, monkeypatch) -> None:
    """四个模板命中缓存后不再回源计算（连 SQL 与逐行聚合一起省掉）。"""
    calls: list[str] = []
    monkeypatch.setattr(repository, "review_version", lambda conn, day: "v1")

    for name in (
        "_limit_up_review",
        "_top_traders_review",
        "_volume_review",
        "_sentiment_review",
    ):
        monkeypatch.setattr(
            repository,
            name,
            lambda *args, _name=name, **kwargs: (calls.append(_name), {"ok": _name})[1],
        )

    conn = _VersionConn()

    @contextmanager
    def fake_connection():
        yield conn

    repo = PgRepository(data_dir=tmp_path, connect_fn=lambda: conn)
    monkeypatch.setattr(PgRepository, "_connection", lambda self: fake_connection())

    for _ in range(2):
        assert repo.limit_up_review(DAY)["ok"] == "_limit_up_review"
        assert repo.top_traders_review(DAY)["ok"] == "_top_traders_review"
        assert repo.volume_review(DAY)["ok"] == "_volume_review"
        assert repo.sentiment_review(DAY)["ok"] == "_sentiment_review"
    assert len(calls) == 4, f"两轮共 4 个模板，应只回源 4 次，实际 {calls}"
    assert cache_size() == 4
