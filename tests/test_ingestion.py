from datetime import date

import pandas as pd

from quant.data.ingestion import akshare_adapter as ak_mod
from quant.data.ingestion.akshare_adapter import _normalize_daily, classify, to_symbol
from quant.data.ingestion.base import IngestionAdapter, call_with_backoff
from quant.data.store import read_daily, store_daily


def _daily_frame(rows: list[tuple]) -> pd.DataFrame:
    return pd.DataFrame(
        rows,
        columns=pd.Index(["date", "open", "high", "low", "close", "volume", "amount"]),
    )


def test_classify_and_symbol():
    assert to_symbol("600519") == "600519.SH"
    assert to_symbol("688001") == "688001.SH"
    assert to_symbol("000001") == "000001.SZ"
    assert to_symbol("300750") == "300750.SZ"
    assert to_symbol("920000") == "920000.BJ"
    assert to_symbol("430047") == "430047.BJ"
    assert to_symbol("600519.SH") == "600519.SH"  # 已带后缀原样返回

    assert classify("605499") == ("SH", "主板")
    assert classify("689009") == ("SH", "科创板")
    assert classify("002594") == ("SZ", "主板")
    assert classify("301270") == ("SZ", "创业板")
    assert classify("837663") == ("BJ", "北交所")

    for bad in ("999999", "500001"):
        try:
            to_symbol(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{bad} 应抛 ValueError")


def test_normalize_daily_maps_columns():
    raw = pd.DataFrame(
        {
            "date": ["2024-09-30", "2024-10-08", "2024-10-09"],
            "open": [1692.0, 1910.0, 1700.0],
            "high": [1759.88, 1910.0, 1700.0],
            "low": [1652.0, 1680.18, 1590.0],
            "close": [1748.0, 1723.0, 1595.15],
            "volume": [15729341.0, 19470947.0, 12019684.0],  # 股
            "amount": [2.698e10, 3.511e10, 1.971e10],
            "turnover": [0.012521, 0.015500, 0.009568],
        }
    )
    out = _normalize_daily(raw, "600519.SH")

    assert list(out.columns) == [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "turnover_rate",
        "amplitude",
        "pct_change",
        "change",
    ]
    assert list(out["date"]) == [date(2024, 9, 30), date(2024, 10, 8), date(2024, 10, 9)]
    # volume 转手
    assert out["volume"].tolist() == [157293, 194709, 120197]
    # 首日衍生字段为 0
    assert out.loc[0, "amplitude"] == 0.0
    assert out.loc[0, "pct_change"] == 0.0
    assert out.loc[0, "change"] == 0.0


def test_normalize_daily_rejects_missing_columns():
    raw = pd.DataFrame({"date": ["2024-09-30"], "open": [1.0]})
    try:
        _normalize_daily(raw, "600519.SH")
    except ValueError as exc:
        assert "缺失关键字段" in str(exc)
    else:
        raise AssertionError("缺列应抛 ValueError")


def test_store_daily_incremental_and_revision(tmp_path):
    symbol = "600519.SH"
    first = _daily_frame(
        [
            (date(2024, 9, 26), 1399.96, 1540.0, 1396.0, 1540.0, 97278, 1.4e10),
            (date(2024, 9, 27), 1600.0, 1629.2, 1565.36, 1629.2, 87922, 1.4e10),
            (date(2024, 9, 30), 1666.0, 1690.0, 1660.0, 1688.0, 87922, 1.4e10),
        ]
    )
    assert store_daily(tmp_path, symbol, first) == 3

    # 增量：9-30 重拉（修订收盘 1685.0）+ 新增 10-08
    second = _daily_frame(
        [
            (date(2024, 9, 30), 1666.0, 1690.0, 1660.0, 1685.0, 87922, 1.4e10),
            (date(2024, 10, 8), 1700.0, 1700.0, 1590.0, 1595.15, 120197, 1.97e10),
        ]
    )
    assert store_daily(tmp_path, symbol, second) == 4

    stored = read_daily(tmp_path, symbol)
    assert stored is not None
    assert len(stored) == 4
    by_day = dict(zip(stored["date"], stored["close"], strict=True))
    assert by_day[date(2024, 9, 30)] == 1685.0  # 修订覆盖旧值
    assert by_day[date(2024, 10, 8)] == 1595.15


def test_store_daily_spans_years(tmp_path):
    symbol = "600519.SH"
    df = _daily_frame(
        [
            (date(2023, 12, 29), 1700.0, 1725.0, 1695.0, 1720.0, 1000, 1.7e9),
            (date(2024, 1, 2), 1720.0, 1730.0, 1680.0, 1685.0, 1100, 1.8e9),
        ]
    )
    store_daily(tmp_path, symbol, df)

    files = sorted(p.name for p in (tmp_path / "daily").glob("year=*/symbol=*"))
    assert files == ["symbol=600519.SH.parquet", "symbol=600519.SH.parquet"]
    dirs = sorted(p.name for p in (tmp_path / "daily").glob("year=*"))
    assert dirs == ["year=2023", "year=2024"]
    result = read_daily(tmp_path, symbol)
    assert result is not None
    assert len(result) == 2


def test_mock_adapter_drives_store(tmp_path):
    """mock 适配器实现协议，端到端驱动日线落库。"""

    class MockAdapter:
        def fetch_daily(self, symbol, start, end):
            assert symbol == "000001.SZ"
            return _daily_frame([(date(2024, 9, 30), 10.0, 10.6, 9.9, 10.5, 100000, 1.0e9)])

        def fetch_events(self, symbol, start, end):
            return pd.DataFrame()

        def fetch_financials(self, symbol):
            return []

        def fetch_calendar(self):
            return pd.DataFrame({"trade_date": [date(2024, 9, 30)]})

    adapter = MockAdapter()
    assert isinstance(adapter, IngestionAdapter)  # 协议结构校验

    df = adapter.fetch_daily("000001.SZ", date(2024, 9, 1), date(2024, 10, 1))
    store_daily(tmp_path, "000001.SZ", df)
    stored = read_daily(tmp_path, "000001.SZ")
    assert stored is not None
    assert stored["close"].tolist() == [10.5]


def test_call_with_backoff_retries_then_succeeds():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("boom")
        return "ok"

    assert call_with_backoff(flaky, attempts=5, base_delay=0.0, max_delay=0.0) == "ok"
    assert calls["n"] == 3


def test_call_with_backoff_raises_after_exhaustion():
    def always_fail():
        raise ConnectionError("boom")

    try:
        call_with_backoff(always_fail, attempts=2, base_delay=0.0, max_delay=0.0)
    except RuntimeError as exc:
        assert "重试 2 次仍失败" in str(exc)
    else:
        raise AssertionError("耗尽重试应抛 RuntimeError")


def test_akshare_adapter_implements_event_and_financial_sources():
    adapter = ak_mod.AkShareAdapter(min_interval=0.0)
    for name in ("fetch_events", "fetch_financials", "fetch_fund_flow_rank"):
        assert callable(getattr(adapter, name))
