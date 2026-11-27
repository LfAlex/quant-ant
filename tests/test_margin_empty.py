"""两融空数据判定与另类数据覆盖率白名单的回归。

背景：交易所当日数据未发布时，akshare 对空表直接赋列名会抛
``Length mismatch``；这类“尚未发布”不能当成取数失败，否则每天白跑重试。
但只缺一所、另一所已有数据时仍必须报错，避免把半份数据当完整结果入库。
"""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pandas as pd
import pytest
from psycopg.connection import Connection

from quant.data import margin as margin_mod
from quant.data.ingestion.alt_refresh import (
    ALT_COVERAGE_CHANNELS,
    record_alt_coverage,
)
from quant.data.margin import fetch_margin_detail

TRADE_DATE = date(2026, 11, 26)
EMPTY_SSE_ERROR = "Length mismatch: Expected axis has 0 elements, new values have 13 elements"


def _limiter() -> MagicMock:
    limiter = MagicMock()
    limiter.wait.return_value = None
    return limiter


def _rows(count: int, prefix: str) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"证券代码": f"{prefix}{index:04d}", "融资买入额": 1.0, "融资余额": 2.0}
            for index in range(count)
        ]
    )


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=["证券代码", "融资买入额", "融资余额"])


def test_both_exchanges_empty_returns_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*, date: str) -> pd.DataFrame:
        raise ValueError(EMPTY_SSE_ERROR)

    monkeypatch.setattr(margin_mod.ak, "stock_margin_detail_sse", unavailable)
    monkeypatch.setattr(margin_mod.ak, "stock_margin_detail_szse", lambda *, date: _empty())

    assert fetch_margin_detail(TRADE_DATE, limiter=_limiter()) == []


def test_one_exchange_empty_while_other_has_rows_still_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(*, date: str) -> pd.DataFrame:
        raise ValueError(EMPTY_SSE_ERROR)

    monkeypatch.setattr(margin_mod.ak, "stock_margin_detail_sse", unavailable)
    monkeypatch.setattr(
        margin_mod.ak, "stock_margin_detail_szse", lambda *, date: _rows(3, "00000")
    )

    with pytest.raises(RuntimeError, match="两融抓取不完整"):
        fetch_margin_detail(TRADE_DATE, limiter=_limiter())


def test_hard_source_error_still_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*, date: str) -> pd.DataFrame:
        raise ConnectionError("上游连接被重置")

    monkeypatch.setattr(margin_mod.ak, "stock_margin_detail_sse", broken)
    monkeypatch.setattr(
        margin_mod.ak, "stock_margin_detail_szse", lambda *, date: _rows(2, "30000")
    )

    with pytest.raises(RuntimeError, match="两融抓取失败"):
        fetch_margin_detail(TRADE_DATE, limiter=_limiter())


def test_coverage_whitelist_matches_table_constraint() -> None:
    assert frozenset({"limit_pool", "top_traders", "margin"}) == ALT_COVERAGE_CHANNELS


def test_record_alt_coverage_skips_channel_outside_whitelist() -> None:
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

    record_alt_coverage(conn, TRADE_DATE, "fund_flow", 10)
    cursor.execute.assert_not_called()

    record_alt_coverage(conn, TRADE_DATE, "limit_pool", 10)
    assert cursor.execute.called
    assert conn.commit.called
