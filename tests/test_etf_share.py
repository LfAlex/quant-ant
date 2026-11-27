from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
from psycopg.connection import Connection

from quant.data.etf_share import (
    CORE_ETFS,
    ETF_SHARE_COLUMNS,
    EtfShareRecord,
    load_etf_shares,
    store_etf_shares,
)
from quant.data.ingestion import akshare_adapter as ak_mod
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.alt_refresh import AltRefreshSettings, refresh_alt_data

T0 = date(2026, 11, 20)


def _mock_conn() -> tuple[MagicMock, MagicMock]:
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


def test_core_etf_list_contains_expected_symbols() -> None:
    assert len(CORE_ETFS) == 18
    assert set(CORE_ETFS) == {
        "510300.SH",
        "510310.SH",
        "510330.SH",
        "159919.SZ",
        "510050.SH",
        "510500.SH",
        "512500.SH",
        "159845.SZ",
        "512100.SH",
        "560010.SH",
        "159629.SZ",
        "159633.SZ",
        "588000.SH",
        "588080.SH",
        "159915.SZ",
        "510180.SH",
        "159901.SZ",
        "515800.SH",
    }


def test_store_and_load_etf_shares() -> None:
    conn, cursor = _mock_conn()
    records = [
        EtfShareRecord(T0, "510300.SH", "沪深300ETF", 12_345.0, 4.25),
        EtfShareRecord(T0, "159919.SZ", "沪深300ETF嘉实", 6_789.0, None),
    ]

    assert store_etf_shares(conn, records) == 2
    cursor.executemany.assert_called_once()
    sql, rows = cursor.executemany.call_args.args
    assert "ON CONFLICT (trade_date, symbol) DO UPDATE" in sql
    assert rows[0] == (T0, "510300.SH", "沪深300ETF", 12_345.0, 4.25, "akshare")
    assert rows[1][4] is None

    cursor.fetchall.return_value = [
        (T0, "510300.SH", "沪深300ETF", 12_345.0, 4.25, "akshare"),
        (T0, "159919.SZ", "沪深300ETF嘉实", 6_789.0, None, "akshare"),
    ]
    frame = load_etf_shares(conn, T0, T0, ["510300.SH", "159919.SZ"])

    assert list(frame.columns) == list(ETF_SHARE_COLUMNS)
    assert frame["symbol"].tolist() == ["510300.SH", "159919.SZ"]
    assert frame["trade_date"].tolist() == [T0, T0]
    assert frame["shares"].tolist() == [12_345.0, 6_789.0]
    assert frame.loc[0, "reference_price"] == 4.25
    assert pd.isna(frame.loc[1, "reference_price"])
    query, params = cursor.execute.call_args.args
    assert "symbol = ANY(%s)" in query
    assert params == [T0, T0, ["510300.SH", "159919.SZ"]]


def test_load_etf_shares_empty_has_standard_columns() -> None:
    conn, cursor = _mock_conn()
    cursor.fetchall.return_value = []

    frame = load_etf_shares(conn, T0, T0)

    assert frame.empty
    assert list(frame.columns) == list(ETF_SHARE_COLUMNS)


def test_fetch_etf_shares_normalizes_filters_and_adds_reference_price(
    monkeypatch,
) -> None:
    adapter = AkShareAdapter(min_interval=0)
    price_calls: list[dict[str, object]] = []

    def _call(fn, **kwargs):
        if fn is ak_mod.ak.fund_etf_scale_sse:
            assert kwargs == {"date": "20261120"}
            return pd.DataFrame(
                {
                    "基金代码": [510300, "510301", "510050"],
                    "基金简称": ["沪深300ETF", "非核心ETF", "上证50ETF"],
                    "基金份额": ["1,234.5", 999, None],
                }
            )
        if fn is ak_mod.ak.fund_scale_daily_szse:
            assert kwargs == {
                "start_date": "20261120",
                "end_date": "20261120",
                "symbol": "ETF",
            }
            return pd.DataFrame(
                {
                    "日期": ["2026-11-20", "2026-11-19", "2026-11-20"],
                    "基金代码": ["159919", "159915", "999999"],
                    "基金简称": ["沪深300ETF嘉实", "创业板ETF", "非核心ETF"],
                    "基金份额": [6789, 100, 100],
                }
            )
        if fn is ak_mod.ak.fund_etf_hist_em:
            price_calls.append(kwargs)
            if kwargs["symbol"] == "159919":
                raise RuntimeError("行情不可用")
            return pd.DataFrame({"日期": ["2026-11-20"], "成交额": [450000], "成交量": [1500]})
        raise AssertionError(f"意外接口调用: {fn}")

    monkeypatch.setattr(adapter, "_call", _call)
    records = adapter.fetch_etf_shares(T0)

    assert [record.symbol for record in records] == ["510300.SH", "159919.SZ"]
    assert records[0].name == "沪深300ETF"
    assert records[0].shares == 1234.5
    assert records[0].reference_price == 3.0
    assert records[1].reference_price is None
    assert [call["symbol"] for call in price_calls] == ["510300", "159919"]
    assert all(call["adjust"] == "" for call in price_calls)


def test_etf_reference_price_falls_back_to_sina_share_volume(monkeypatch) -> None:
    adapter = AkShareAdapter(min_interval=0)

    def _call(fn, **kwargs):
        if fn is ak_mod.ak.fund_etf_hist_em:
            raise RuntimeError("东财不可用")
        if fn is ak_mod.ak.fund_etf_hist_sina:
            assert kwargs == {"symbol": "sh510300"}
            return pd.DataFrame(
                {"date": ["2026-11-20"], "amount": [8_000_000_000], "volume": [2_000_000_000]}
            )
        raise AssertionError(f"意外接口调用: {fn}")

    monkeypatch.setattr(adapter, "_call", _call)

    assert adapter._fetch_etf_reference_price("510300.SH", T0) == 4.0


def test_fetch_etf_shares_allows_zero_volume_price(monkeypatch) -> None:
    adapter = AkShareAdapter(min_interval=0)

    def _call(fn, **kwargs):
        if fn is ak_mod.ak.fund_etf_scale_sse:
            return pd.DataFrame(
                {"基金代码": ["510300"], "基金简称": ["沪深300ETF"], "基金份额": [100]}
            )
        if fn is ak_mod.ak.fund_scale_daily_szse:
            return pd.DataFrame(columns=["日期", "基金代码", "基金简称", "基金份额"])
        if fn is ak_mod.ak.fund_etf_hist_em:
            return pd.DataFrame({"日期": ["2026-11-20"], "成交额": [0], "成交量": [0]})
        raise AssertionError(f"意外接口调用: {fn}")

    monkeypatch.setattr(adapter, "_call", _call)
    records = adapter.fetch_etf_shares(T0)

    assert len(records) == 1
    assert records[0].reference_price is None


class _FailingEtfSource:
    def fund_flow(self, trade_date: date) -> list:
        return []

    def limit_pool(self, trade_date: date) -> list:
        return []

    def margin(self, trade_date: date) -> list:
        return []

    def top_traders(self, trade_date: date) -> list:
        return []

    def etf_share(self, trade_date: date) -> list:
        raise RuntimeError("ETF 上游失败")

    def events(self, symbol: str, start: date, end: date) -> list:
        return []

    def valuation(self, symbol: str, start: date, end: date) -> list:
        return []

    def financials(self, symbol: str, start_year: int) -> tuple[list, str]:
        return [], "baostock"

    def industry(self) -> list:
        return []

    def close(self) -> None:
        pass


def test_refresh_alt_data_etf_failure_does_not_block_other_channels(
    tmp_path: Path,
) -> None:
    conn, _ = _mock_conn()
    settings = AltRefreshSettings(
        symbol_limit=0,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    result = refresh_alt_data(conn, T0, [], source=_FailingEtfSource(), settings=settings)

    assert set(result.failures) == {"etf_share"}
    assert "ETF 上游失败" in result.failures["etf_share"]
    assert {"fund_flow", "limit_pool", "margin", "top_traders", "events", "valuation"} <= set(
        result.refreshed
    )
