from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.data.adjust import CorporateEvent
from quant.data.ingestion import akshare_adapter
from quant.data.ingestion.akshare_adapter import COMPANY_PROFILE_FIELDS
from quant.data.minute_store import empty_minute_frame, normalize_minute_frame
from quant.intraday.confirm import UnavailableRealtimeSource
from quant.intraday.strategy import IntradaySnapshot
from quant.stock_detail import (
    INDICATOR_COLUMNS,
    StockDetailService,
    aligned_kline_view,
    build_kline,
    estimate_chip_distribution,
)


def _daily(rows: int = 90) -> pd.DataFrame:
    close = np.linspace(10, 25, rows) + np.sin(np.arange(rows) / 4)
    return pd.DataFrame(
        {
            "date": pd.bdate_range("2026-01-05", periods=rows).date,
            "open": close - 0.2,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": np.arange(rows) + 1000,
            "amount": (np.arange(rows) + 1000) * close * 100,
            "turnover_rate": 0.01,
            "pct_change": 0.0,
            "change": 0.0,
        }
    )


def test_build_kline_skips_suspended_sessions() -> None:
    raw = _daily(5)
    suspended = str(raw.loc[2, "date"])
    raw.loc[2, ["open", "high", "low", "close"]] = raw.loc[1, "close"]
    raw.loc[2, ["volume", "amount"]] = 0

    bars = build_kline(raw, "000001.SZ", adjust="raw", limit=10)

    assert len(bars) == 4
    assert suspended not in [bar["date"] for bar in bars]
    assert [bar["date"] for bar in bars] == [
        str(day) for day in raw["date"] if str(day) != suspended
    ]


@pytest.mark.parametrize(
    "symbol", ["000001.SH", "399001.SZ", "000688.SH", "399006.SZ", "899050.BJ"]
)
def test_index_raw_daily_uses_index_store_and_normalizes(
    monkeypatch, tmp_path, symbol: str
) -> None:
    stored = pd.DataFrame(
        {
            "trade_date": ["2026-01-06", "2026-01-05", "2026-01-06"],
            "open": ["12", "10", "12.2"],
            "high": ["13", "11", "13.2"],
            "low": ["11", "9", "11.2"],
            "close": ["12.5", "10.5", "12.7"],
            "volume": ["100", "200", "300"],
            "amount": ["1200", "2000", "3600"],
        }
    )
    calls = []

    def load(data_dir, index_symbol):
        calls.append((data_dir, index_symbol))
        return stored.copy()

    def unexpected_stock_read(*_args):
        raise AssertionError("指数不应读取股票日线")

    monkeypatch.setattr("quant.stock_detail.load_index_daily", load)
    monkeypatch.setattr("quant.stock_detail.read_daily", unexpected_stock_read)
    service = StockDetailService(cast(Any, None), tmp_path)

    frame = service._raw_daily(symbol)

    assert calls == [(tmp_path, symbol)]
    assert list(frame["date"]) == [date(2026, 1, 5), date(2026, 1, 6)]
    assert frame["open"].tolist() == [10.0, 12.2]
    assert frame["close"].tolist() == [10.5, 12.7]
    assert "trade_date" not in frame


def test_kline_calculates_indicators_before_limiting_window() -> None:
    raw = _daily()
    bars = build_kline(raw, "600000.SH", period="day", adjust="raw", limit=30)

    assert len(bars) == 30
    assert bars[0]["ma"]["60"] is not None
    assert bars[-1]["ma"]["5"] == pytest.approx(raw["close"].tail(5).mean())
    assert bars[-1]["dif"] is not None
    assert bars[-1]["dea"] is not None
    assert bars[-1]["macd"] == pytest.approx(2 * (bars[-1]["dif"] - bars[-1]["dea"]))
    assert bars[-1]["j"] == pytest.approx(3 * bars[-1]["k"] - 2 * bars[-1]["d"])


def test_kline_aggregates_week_and_month_from_daily() -> None:
    raw = _daily()
    daily = build_kline(raw, "600000.SH", adjust="raw", limit=100)
    weekly = build_kline(raw, "600000.SH", period="week", adjust="raw", limit=100)
    monthly = build_kline(raw, "600000.SH", period="month", adjust="raw", limit=100)

    assert len(daily) == 90
    assert 0 < len(weekly) < len(daily)
    assert 0 < len(monthly) < len(weekly)
    assert daily[-1]["close"] == weekly[-1]["close"] == monthly[-1]["close"]
    assert weekly[-1]["volume"] > daily[-1]["volume"]


def test_kline_aggregates_year_from_daily() -> None:
    raw = _daily()
    monthly = build_kline(raw, "600000.SH", period="month", adjust="raw", limit=100)
    yearly = build_kline(raw, "600000.SH", period="year", adjust="raw", limit=100)

    assert 0 < len(yearly) < len(monthly)
    # 年末收盘应对齐该年最后一根日线，不能凭空造出更晚的日期
    assert yearly[-1]["close"] == monthly[-1]["close"]
    assert yearly[-1]["date"] <= monthly[-1]["date"]
    assert yearly[-1]["volume"] >= monthly[-1]["volume"]


def test_kline_empty_frame_returns_empty_without_fabrication() -> None:
    assert build_kline(pd.DataFrame(), "600000.SH") == []


def test_chip_distribution_is_normalized_estimate() -> None:
    payload = estimate_chip_distribution(_daily(), "600000.SH", window=60, bin_count=30)

    assert payload["as_of"] == "2026-05-08"
    assert len(payload["points"]) == 30
    assert sum(point["weight_pct"] for point in payload["points"]) == pytest.approx(100)
    assert payload["average_cost"] > 0
    assert 0 <= payload["profit_ratio_pct"] <= 100


def test_chip_distribution_historical_end_excludes_future_bars() -> None:
    raw = _daily()
    end = raw["date"].iloc[29]
    service = StockDetailService.__new__(StockDetailService)
    service._profile = lambda symbol: {}
    service._raw_daily = lambda symbol: raw
    service._events = lambda symbol: []

    payload = service.chips("600000.SH", window=60, end=end)

    assert payload["as_of"] == end.isoformat()
    assert payload["latest_close"] == pytest.approx(raw["close"].iloc[29])


def test_chip_distribution_supports_market_index(monkeypatch, tmp_path) -> None:
    raw = _daily()
    monkeypatch.setattr(
        "quant.stock_detail.load_index_daily",
        lambda _data_dir, _symbol: raw.rename(columns={"date": "trade_date"}),
    )
    service = StockDetailService(cast(Any, None), tmp_path, indicator_store=_MemoryIndicatorStore())

    def unexpected_stock_query(*_args):
        raise AssertionError("指数筹码不应查询股票资料或公司行为")

    monkeypatch.setattr(service, "_profile", unexpected_stock_query)
    monkeypatch.setattr(service, "_events", unexpected_stock_query)

    payload = service.chips("000001.sh", window=60)

    assert payload["symbol"] == "000001.SH"
    assert payload["as_of"] == raw["date"].iloc[-1].isoformat()
    assert len(payload["points"]) > 0
    assert payload["average_cost"] > 0


class _ChipRepository:
    def __init__(self) -> None:
        self.call: tuple[str, int, date | None] | None = None

    def stock_chips(
        self, symbol: str, window: int = 120, end: date | None = None
    ) -> dict[str, Any]:
        self.call = (symbol, window, end)
        return {"symbol": symbol, "as_of": end.isoformat() if end else None, "points": []}


def test_chip_endpoint_accepts_historical_end() -> None:
    repo = _ChipRepository()
    app = create_app(cast(Any, repo), static_dir="/nonexistent-dist")
    with TestClient(app) as client:
        response = client.get("/api/stocks/600000.SH/chip-distribution?end=2026-02-02")

    assert response.status_code == 200
    assert repo.call == ("600000.SH", 120, date(2026, 2, 2))


def test_kline_rsi_boll_and_aligned_view() -> None:
    raw = _daily()
    bars = build_kline(raw, "600000.SH", adjust="raw", limit=100)

    assert bars[13]["rsi"] is None
    assert bars[14]["rsi"] is not None
    assert 0 <= bars[-1]["rsi"] <= 100
    expected_mid = raw["close"].tail(20).mean()
    expected_std = raw["close"].tail(20).std(ddof=0)
    assert bars[-1]["boll_mid"] == pytest.approx(expected_mid)
    assert bars[-1]["boll_upper"] == pytest.approx(expected_mid + 2 * expected_std)
    assert bars[-1]["boll_lower"] == pytest.approx(expected_mid - 2 * expected_std)

    view = aligned_kline_view(bars)
    assert len(view["kline"]) == len(bars)
    assert view["kline"][-1]["time"] == bars[-1]["date"]
    for group in view["indicators"].values():
        for values in group.values():
            assert len(values) == len(bars)
    assert view["indicators"]["macd"]["hist"][-1] == bars[-1]["macd"]
    assert view["indicators"]["rsi"]["value"][-1] == bars[-1]["rsi"]


def test_kline_date_range_keeps_full_history_warmup() -> None:
    raw = _daily()
    start = raw["date"].iloc[70]
    bars = build_kline(raw, "600000.SH", adjust="raw", start=start, limit=100)

    assert bars[0]["date"] == start.isoformat()
    assert bars[0]["ma"]["60"] is not None
    assert bars[0]["rsi"] is not None
    assert bars[0]["boll_mid"] is not None
    with pytest.raises(ValueError, match="起始日晚于结束日"):
        build_kline(raw, "600000.SH", start="2026-05-01", end="2026-04-01")


def test_kline_hfq_and_qfq_only_adjust_prices() -> None:
    raw = _daily(10)
    event = CorporateEvent(
        symbol="600000.SH",
        ex_date=raw["date"].iloc[5],
        event_type="share_div",
        share_ratio=1,
    )
    raw_bars = build_kline(raw, "600000.SH", adjust="raw", limit=20)
    qfq = build_kline(raw, "600000.SH", events=[event], adjust="qfq", limit=20)
    hfq = build_kline(raw, "600000.SH", events=[event], adjust="hfq", limit=20)

    assert qfq[0]["close"] == pytest.approx(raw_bars[0]["close"] / 2)
    assert qfq[-1]["close"] == pytest.approx(raw_bars[-1]["close"])
    assert hfq[0]["close"] == pytest.approx(raw_bars[0]["close"])
    assert hfq[-1]["close"] == pytest.approx(raw_bars[-1]["close"] * 2)
    assert qfq[-1]["volume"] == hfq[-1]["volume"] == raw_bars[-1]["volume"]


class _MemoryIndicatorStore:
    def __init__(self, *, fail_read: bool = False, fail_write: bool = False) -> None:
        self.fail_read = fail_read
        self.fail_write = fail_write
        self.values: dict[tuple[str, ...], pd.DataFrame] = {}
        self.reads: list[tuple[str, ...]] = []
        self.writes: list[tuple[str, ...]] = []

    def read(
        self, symbol: str, adjust: str, algorithm_version: str, source_hash: str
    ) -> pd.DataFrame | None:
        key = (symbol, adjust, algorithm_version, source_hash)
        self.reads.append(key)
        if self.fail_read:
            raise RuntimeError("read unavailable")
        return self.values.get(key)

    def write(
        self,
        frame: pd.DataFrame,
        symbol: str,
        adjust: str,
        algorithm_version: str,
        source_hash: str,
    ) -> int:
        key = (symbol, adjust, algorithm_version, source_hash)
        self.writes.append(key)
        if self.fail_write:
            raise RuntimeError("write unavailable")
        self.values[key] = frame[["date", *INDICATOR_COLUMNS]].copy()
        return len(frame)


class _KlineService(StockDetailService):
    def __init__(
        self,
        raw: pd.DataFrame,
        store: _MemoryIndicatorStore,
        events: list[CorporateEvent] | None = None,
    ) -> None:
        super().__init__(cast(Any, None), ".", indicator_store=store)
        self.raw = raw
        self.events = events or []

    def _profile(self, symbol: str) -> dict[str, Any]:
        return {"symbol": symbol}

    def _raw_daily(self, symbol: str) -> pd.DataFrame:
        return self.raw.copy()

    def _events(self, symbol: str) -> list[CorporateEvent]:
        return self.events


def test_index_kline_skips_stock_profile_and_corporate_events(monkeypatch, tmp_path) -> None:
    raw = _daily()
    monkeypatch.setattr(
        "quant.stock_detail.load_index_daily",
        lambda _data_dir, _symbol: raw.rename(columns={"date": "trade_date"}),
    )
    service = StockDetailService(cast(Any, None), tmp_path, indicator_store=_MemoryIndicatorStore())

    def unexpected_stock_query(*_args):
        raise AssertionError("指数 K 线不应查询股票资料或公司行为")

    monkeypatch.setattr(service, "_profile", unexpected_stock_query)
    monkeypatch.setattr(service, "_events", unexpected_stock_query)

    payload = service.kline("000001.sh", "day", "qfq", 100)

    assert payload["symbol"] == "000001.SH"
    assert payload["bars"][-1]["date"] == raw["date"].iloc[-1].isoformat()
    assert payload["bars"][-1]["close"] == pytest.approx(raw["close"].iloc[-1])


def test_index_overview_uses_index_profile_and_quote(monkeypatch, tmp_path) -> None:
    raw = _daily()
    monkeypatch.setattr(
        "quant.stock_detail.load_index_daily",
        lambda _data_dir, _symbol: raw.rename(columns={"date": "trade_date"}),
    )
    service = StockDetailService(cast(Any, None), tmp_path, indicator_store=_MemoryIndicatorStore())

    def unexpected_stock_query(*_args):
        raise AssertionError("指数概览不应查询股票资料")

    monkeypatch.setattr(service, "_profile", unexpected_stock_query)

    payload = service.overview("000001.sh")

    assert payload["profile"]["name"] == "上证指数"
    assert payload["profile"]["board"] == "指数"
    assert payload["quote"]["trade_date"] == raw["date"].iloc[-1].isoformat()
    assert payload["quote"]["amount"] > 0


def test_indicator_cache_miss_writes_then_hit_skips_recalculation(monkeypatch) -> None:
    store = _MemoryIndicatorStore()
    service = _KlineService(_daily(), store)

    first = service.kline("600000.SH", "day", "raw", 100)
    assert first["indicator_meta"] == {
        "algorithm_version": first["indicator_meta"]["algorithm_version"],
        "source": "python",
        "cache": "written",
    }
    assert len(store.writes) == 1

    def unexpected_recalculation(_frame: pd.DataFrame) -> pd.DataFrame:
        raise AssertionError("缓存命中不应重算指标")

    monkeypatch.setattr("quant.stock_detail._add_indicators", unexpected_recalculation)
    second = service.kline("600000.SH", "day", "raw", 100)
    assert second["indicator_meta"]["source"] == "clickhouse"
    assert second["indicator_meta"]["cache"] == "hit"
    assert second["bars"] == first["bars"]
    assert len(store.writes) == 1


def test_indicator_cache_source_hash_change_invalidates_previous_entry() -> None:
    raw = _daily()
    store = _MemoryIndicatorStore()
    service = _KlineService(raw, store)
    service.kline("600000.SH", "day", "raw", 100)

    raw.loc[raw.index[-1], "close"] += 1
    updated = service.kline("600000.SH", "day", "raw", 100)

    assert len(store.writes) == 2
    assert store.writes[0][-1] != store.writes[1][-1]
    assert updated["indicator_meta"]["cache"] == "written"


@pytest.mark.parametrize(("fail_read", "fail_write"), [(True, False), (False, True)])
def test_indicator_cache_failures_return_identical_python_values(
    fail_read: bool, fail_write: bool
) -> None:
    raw = _daily()
    baseline = _KlineService(raw, _MemoryIndicatorStore()).kline("600000.SH", "day", "raw", 100)
    store = _MemoryIndicatorStore(fail_read=fail_read, fail_write=fail_write)

    degraded = _KlineService(raw, store).kline("600000.SH", "day", "raw", 100)

    assert degraded["bars"] == baseline["bars"]
    assert degraded["indicators"] == baseline["indicators"]
    assert degraded["indicator_meta"]["source"] == "python"
    assert degraded["indicator_meta"]["cache"] == "python_fallback"


def test_build_kline_supports_custom_ma_windows() -> None:
    raw = _daily(80)
    bars = build_kline(raw, "000001.SZ", adjust="raw", limit=10, ma_windows=(3, 7))

    assert bars
    assert all(set(bar["ma"]) == {"3", "7"} for bar in bars)
    assert bars[-1]["ma"]["3"] is not None

    view = aligned_kline_view(bars, (3, 7))
    assert set(view["indicators"]["ma"]) == {"3", "7"}
    assert len(view["indicators"]["ma"]["7"]) == len(bars)


def test_custom_ma_windows_bypass_indicator_cache() -> None:
    store = _MemoryIndicatorStore()
    service = _KlineService(_daily(), store)

    payload = service.kline("600000.SH", "day", "raw", 100, ma_windows=(3, 7))

    assert payload["indicator_meta"]["cache"] == "disabled"
    assert set(payload["bars"][-1]["ma"]) == {"3", "7"}
    assert set(payload["indicators"]["ma"]) == {"3", "7"}
    assert store.writes == []


class _MemoryMinuteStore:
    name = "memory"

    def __init__(self, frame: pd.DataFrame | None = None) -> None:
        self.frame = empty_minute_frame() if frame is None else normalize_minute_frame(frame)
        self.writes = 0

    def read(self, symbols=None, start=None, end=None) -> pd.DataFrame:
        assert symbols == "600000.SH"
        return self.frame.copy()

    def write(self, frame: pd.DataFrame) -> int:
        self.writes += 1
        self.frame = normalize_minute_frame(pd.concat([self.frame, frame], ignore_index=True))
        return len(frame)

    def available(self) -> bool:
        return True

    def close(self) -> None:
        return None


def _service_minutes(days: list[str], bars_per_day: int = 240) -> pd.DataFrame:
    frames = []
    for day in days:
        stamps = pd.date_range(f"{day} 09:31", periods=120, freq="min").append(
            pd.date_range(f"{day} 13:01", periods=120, freq="min")
        )[:bars_per_day]
        close = np.arange(bars_per_day, dtype=float) / 100 + 10
        frames.append(
            pd.DataFrame(
                {
                    "datetime": stamps,
                    "symbol": "600000.SH",
                    "open": close - 0.1,
                    "high": close + 0.2,
                    "low": close - 0.2,
                    "close": close,
                    "volume": 1000.0,
                    "amount": close * 1000,
                }
            )
        )
    return pd.concat(frames, ignore_index=True)


class _MinuteService(StockDetailService):
    def __init__(
        self,
        raw: pd.DataFrame,
        store: _MemoryMinuteStore,
        *,
        history_minutes: Callable[[str, date], pd.DataFrame] | None = None,
    ) -> None:
        super().__init__(
            cast(Any, None),
            ".",
            minute_store=store,
            # 默认不触网：只有显式传入才走「历史分时回退」分支。
            history_minutes=history_minutes or (lambda *_: empty_minute_frame()),
        )
        self.raw = raw

    def _profile(self, symbol: str) -> dict[str, Any]:
        return {"symbol": symbol}

    def _raw_daily(self, symbol: str) -> pd.DataFrame:
        return self.raw.copy()


def _minute_service(
    days: list[str], cached_days: list[str]
) -> tuple[_MinuteService, _MemoryMinuteStore]:
    daily = _daily(len(days)).assign(date=[pd.Timestamp(day).date() for day in days])
    store = _MemoryMinuteStore(_service_minutes(cached_days) if cached_days else None)
    return _MinuteService(daily, store), store


def test_index_minute_kline_and_intraday_skip_stock_profile(monkeypatch) -> None:
    days = ["2026-11-19", "2026-11-20"]
    daily = _daily(len(days)).assign(date=[pd.Timestamp(day).date() for day in days])
    minutes = _service_minutes(days).assign(symbol="000001.SH")
    service = StockDetailService.__new__(StockDetailService)

    def unexpected_stock_query(*_args):
        raise AssertionError("指数分钟行情不应查询股票资料")

    monkeypatch.setattr(service, "_profile", unexpected_stock_query)
    monkeypatch.setattr(service, "_raw_daily", lambda _symbol: daily.copy())
    monkeypatch.setattr(service, "_read_minutes", lambda _symbol: (minutes.copy(), "memory"))

    kline = service.minute_kline("000001.sh", "5", 10)
    intraday = service.intraday("000001.sh")

    assert kline["symbol"] == "000001.SH"
    assert kline["bars"][-1]["datetime"] == "2026-11-20T15:00:00"
    assert intraday["symbol"] == "000001.SH"
    assert intraday["trade_date"] == "2026-11-20"
    assert intraday["previous_close"] == pytest.approx(daily["close"].iloc[0])


def test_minute_kline_raw_response_and_full_history_indicator_warmup(monkeypatch) -> None:
    days = ["2026-11-19", "2026-11-20"]
    service, _ = _minute_service(days, days)
    monkeypatch.setattr(
        "quant.stock_detail.fetch_minute_bars",
        lambda *_args: (_ for _ in ()).throw(AssertionError("新鲜缓存不应补数")),
    )

    payload = service.minute_kline("600000.sh", "5", 10)

    assert payload["symbol"] == "600000.SH"
    assert payload["period"] == "5" and payload["adjust"] == "raw"
    assert payload["volume_unit"] == "股"
    assert len(payload["bars"]) == 10
    assert payload["bars"][0]["ma"]["60"] is not None
    assert payload["bars"][-1]["dif"] is not None
    assert payload["bars"][-1]["datetime"] == "2026-11-20T15:00:00"
    assert payload["kline"][-1]["time"] == payload["bars"][-1]["datetime"]
    assert payload["bars"][-1]["volume"] == 5000
    assert payload["bars"][-1]["close"] == pytest.approx(12.39)


def test_minute_kline_stale_cache_fetches_one_minute_and_writes_back(monkeypatch) -> None:
    service, store = _minute_service(["2026-11-19", "2026-11-20"], ["2026-11-19"])
    calls = []

    def fetch(symbol: str, period: str) -> pd.DataFrame:
        calls.append((symbol, period))
        return _service_minutes(["2026-11-20"], bars_per_day=2)

    monkeypatch.setattr("quant.stock_detail.fetch_minute_bars", fetch)
    payload = service.minute_kline("600000.SH", "1", 10)

    assert calls == [("600000.SH", "1")]
    assert store.writes == 1
    assert payload["bars"][-1]["datetime"] == "2026-11-20T09:32:00"


def test_minute_refresh_failure_preserves_cache_and_warns(monkeypatch) -> None:
    service, _ = _minute_service(["2026-11-19", "2026-11-20"], ["2026-11-19"])
    warnings = []
    monkeypatch.setattr(
        "quant.stock_detail.fetch_minute_bars",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("网络断开")),
    )
    monkeypatch.setattr("quant.stock_detail.logger.warning", lambda *args: warnings.append(args))

    payload = service.minute_kline("600000.SH", "1", 1)

    assert payload["bars"][0]["datetime"] == "2026-11-19T15:00:00"
    assert warnings and "保留本地缓存" in warnings[0][0]


def test_minute_refresh_failure_without_cache_is_clear(monkeypatch) -> None:
    service, _ = _minute_service(["2026-11-20"], [])
    monkeypatch.setattr(
        "quant.stock_detail.fetch_minute_bars",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("网络断开")),
    )

    with pytest.raises(RuntimeError, match="无本地分钟缓存.*网络断开"):
        service.minute_kline("600000.SH", "1", 10)


def test_intraday_adds_real_opening_point_and_preserves_cached_minutes() -> None:
    days = ["2026-11-19", "2026-11-20"]
    service, store = _minute_service(days, days)

    payload = service.intraday("600000.SH")

    assert payload["trade_date"] == "2026-11-20"
    assert len(payload["points"]) == 241
    opening = payload["points"][0]
    assert opening == {
        "datetime": "2026-11-20T09:30:00",
        "time": "09:30",
        "open": pytest.approx(9.9),
        "high": pytest.approx(9.9),
        "low": pytest.approx(9.9),
        "close": pytest.approx(9.9),
        "volume": 0.0,
        "amount": 0.0,
    }
    assert payload["points"][1]["datetime"] == "2026-11-20T09:31:00"
    assert payload["points"][1]["volume"] == 1000.0
    times = [point["time"] for point in payload["points"]]
    assert "11:30" in times and "13:01" in times
    assert not any(time.startswith("12:") for time in times)
    assert payload["points"][-1]["datetime"] == "2026-11-20T15:00:00"
    latest_cached = store.frame[store.frame["datetime"].dt.date == date(2026, 11, 20)]
    assert len(latest_cached) == 240
    assert latest_cached["datetime"].min() == pd.Timestamp("2026-11-20 09:31")


def test_intraday_existing_opening_point_is_not_duplicated() -> None:
    day = "2026-11-20"
    raw = _service_minutes([day])
    opening = raw.iloc[[0]].copy()
    opening.loc[:, "datetime"] = pd.Timestamp(f"{day} 09:30")
    opening.loc[:, ["open", "high", "low", "close"]] = 8.8
    opening.loc[:, ["volume", "amount"]] = [123.0, 456.0]
    raw = pd.concat([opening, raw], ignore_index=True)
    daily = _daily(1).assign(date=[pd.Timestamp(day).date()])
    service = _MinuteService(daily, _MemoryMinuteStore(raw))

    payload = service.intraday("600000.SH")

    assert len(payload["points"]) == 241
    assert [point["time"] for point in payload["points"]].count("09:30") == 1
    assert payload["points"][0]["close"] == 8.8
    assert payload["points"][0]["volume"] == 123.0
    assert payload["points"][0]["amount"] == 456.0


def test_intraday_late_first_point_does_not_fabricate_opening() -> None:
    day = "2026-11-20"
    raw = _service_minutes([day]).iloc[1:].reset_index(drop=True)
    daily = _daily(1).assign(date=[pd.Timestamp(day).date()])
    service = _MinuteService(daily, _MemoryMinuteStore(raw))

    payload = service.intraday("600000.SH")

    assert len(payload["points"]) == 239
    assert payload["points"][0]["time"] == "09:32"
    assert all(point["time"] != "09:30" for point in payload["points"])


def test_intraday_empty_cache_keeps_empty_response() -> None:
    service, _ = _minute_service(["2026-11-20"], [])
    service._read_minutes = lambda _symbol: (empty_minute_frame(), "memory")  # type: ignore[method-assign]

    payload = service.intraday("600000.SH")

    assert payload["trade_date"] is None
    assert payload["points"] == []
    assert payload["period"] is None


def test_intraday_by_date_returns_requested_day_and_prior_close() -> None:
    days = ["2026-11-18", "2026-11-19", "2026-11-20"]
    service, _ = _minute_service(days, days)
    expected_prior_close = _daily(len(days)).iloc[1]["close"]

    payload = service.intraday("600000.SH", date(2026, 11, 20))

    assert payload["trade_date"] == "2026-11-20"
    assert payload["period"] == "1"
    assert payload["previous_close"] == pytest.approx(expected_prior_close)
    assert payload["points"][0]["time"] == "09:30"
    assert payload["points"][-1]["datetime"] == "2026-11-20T15:00:00"


def test_intraday_by_date_without_that_day_returns_empty() -> None:
    service, _ = _minute_service(["2026-11-20"], ["2026-11-20"])

    payload = service.intraday("600000.SH", date(2026, 11, 17))

    assert payload["trade_date"] is None
    assert payload["points"] == []
    assert payload["period"] is None


def test_intraday_reports_five_minute_granularity_without_fake_opening() -> None:
    day = "2026-11-20"
    stamps = pd.date_range(f"{day} 09:35", periods=24, freq="5min").append(
        pd.date_range(f"{day} 13:05", periods=24, freq="5min")
    )
    raw = pd.DataFrame(
        {
            "datetime": stamps,
            "symbol": "600000.SH",
            "open": 10.0,
            "high": 10.2,
            "low": 9.8,
            "close": 10.1,
            "volume": 1000.0,
            "amount": 10100.0,
        }
    )
    daily = _daily(1).assign(date=[pd.Timestamp(day).date()])
    service = _MinuteService(daily, _MemoryMinuteStore(raw))

    payload = service.intraday("600000.SH", pd.Timestamp(day).date())

    assert payload["period"] == "5"
    assert len(payload["points"]) == 48
    assert payload["points"][0]["time"] == "09:35"


def _five_minute_history(day: str, symbol: str = "600000.SH") -> pd.DataFrame:
    stamps = pd.date_range(f"{day} 09:35", periods=24, freq="5min").append(
        pd.date_range(f"{day} 13:05", periods=24, freq="5min")
    )
    return pd.DataFrame(
        {
            "datetime": stamps,
            "symbol": symbol,
            "open": 10.0,
            "high": 10.2,
            "low": 9.8,
            "close": 10.1,
            "volume": 1000.0,
            "amount": 10100.0,
        }
    )


def test_intraday_by_date_falls_back_to_history_source() -> None:
    days = ["2026-11-13", "2026-11-16", "2026-11-17", "2026-11-20"]
    service, _ = _minute_service(days, ["2026-11-20"])
    calls: list[tuple[str, date]] = []
    expected_prior_close = _daily(len(days)).iloc[1]["close"]

    def fake_history(symbol: str, day: date) -> pd.DataFrame:
        calls.append((symbol, day))
        return _five_minute_history(day.isoformat())

    service.history_minutes = fake_history

    payload = service.intraday("600000.SH", date(2026, 11, 17))

    assert calls == [("600000.SH", date(2026, 11, 17))]
    assert payload["trade_date"] == "2026-11-17"
    assert payload["source"] == "baostock"
    assert payload["period"] == "5"
    assert payload["previous_close"] == pytest.approx(expected_prior_close)
    assert len(payload["points"]) == 48
    assert payload["points"][0]["time"] == "09:35"


def test_intraday_history_fallback_failure_returns_empty_day() -> None:
    service, _ = _minute_service(["2026-11-16", "2026-11-20"], ["2026-11-20"])

    def broken_history(_symbol: str, _day: date) -> pd.DataFrame:
        raise ConnectionError("historical source down")

    service.history_minutes = broken_history

    payload = service.intraday("600000.SH", date(2026, 11, 17))

    assert payload["trade_date"] is None
    assert payload["points"] == []
    assert payload["period"] is None
    assert payload["source"] == "memory"


def test_intraday_local_day_skips_history_fallback() -> None:
    days = ["2026-11-19", "2026-11-20"]
    service, _ = _minute_service(days, days)

    def unexpected_history(*_args: Any) -> pd.DataFrame:
        raise AssertionError("本地已有当日分钟线，不应回退历史源")

    service.history_minutes = unexpected_history

    payload = service.intraday("600000.SH", date(2026, 11, 20))

    assert payload["source"] == "memory"
    assert payload["period"] == "1"


def test_intraday_cold_cache_runtime_error_falls_back_to_history() -> None:
    service, _ = _minute_service(["2026-11-16", "2026-11-17"], [])

    def broken_read(_symbol: str) -> tuple[pd.DataFrame, str]:
        raise RuntimeError("分钟补数失败")

    service._read_minutes = broken_read  # type: ignore[method-assign]
    service.history_minutes = lambda symbol, day: _five_minute_history(day.isoformat())

    payload = service.intraday("600000.SH", date(2026, 11, 17))

    assert payload["trade_date"] == "2026-11-17"
    assert payload["source"] == "baostock"
    assert payload["period"] == "5"


def test_intraday_cold_cache_without_day_still_raises() -> None:
    service, _ = _minute_service(["2026-11-17"], [])

    def broken_read(_symbol: str) -> tuple[pd.DataFrame, str]:
        raise RuntimeError("分钟补数失败")

    service._read_minutes = broken_read  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="分钟补数失败"):
        service.intraday("600000.SH")


def _minute(minute: int = 0, close: float = 10.0) -> IntradaySnapshot:
    return IntradaySnapshot(
        symbol="600000.SH",
        datetime=datetime(2026, 11, 14, 9, 31) + timedelta(minutes=minute),
        open=close - 0.1,
        high=close + 0.2,
        low=close - 0.2,
        close=close,
        volume=100.0 + minute,
        amount=close * (100.0 + minute),
    )


class _GatedSource:
    def __init__(self, snapshots: list[IntradaySnapshot]) -> None:
        self._snapshots = snapshots
        self.release = threading.Event()

    def available(self) -> bool:
        return True

    def snapshots(self):
        assert self.release.wait(2)
        yield from self._snapshots


class _RealtimeRepository:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, Any]], str, str]] = []

    def stock_realtime_bars(
        self,
        symbol: str,
        snapshots: list[dict[str, Any]],
        period: str,
        adjust: str,
        ma_windows: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        copied = [dict(item) for item in snapshots]
        self.calls.append((symbol, copied, period, adjust))
        latest = copied[-1]
        bar = {
            "date": str(latest["datetime"])[:10],
            **{key: latest[key] for key in ("open", "high", "low", "close", "volume", "amount")},
            "turnover_rate": None,
            "pct_change": None,
            "change": None,
            "dif": 1.0,
            "dea": 0.5,
            "macd": 1.0,
            "k": 50.0,
            "d": 45.0,
            "j": 60.0,
            "rsi": 55.0,
            "boll_mid": 10.0,
            "boll_upper": 11.0,
            "boll_lower": 9.0,
            "ma": {str(window): 10.0 for window in (5, 10, 20, 60)},
        }
        return {"bar": bar, **aligned_kline_view([bar])}


def test_websocket_without_realtime_source_is_explicitly_unavailable() -> None:
    app = create_app(
        cast(Any, object()),
        static_dir="/nonexistent-dist",
        realtime_source=UnavailableRealtimeSource("未配置实时行情"),
    )
    with TestClient(app) as client, client.websocket_connect("/ws/stocks/600000.SH/bars") as socket:
        assert socket.receive_json() == {
            "type": "status",
            "seq": 0,
            "status": "unavailable",
            "reason": "未配置实时行情",
        }


def test_websocket_kline_recalculates_and_upserts_backend_indicator_bar() -> None:
    source = _GatedSource([_minute(), _minute(close=10.2), _minute(1, close=10.3)])
    repo = _RealtimeRepository()
    app = create_app(cast(Any, repo), static_dir="/nonexistent-dist", realtime_source=source)
    with (
        TestClient(app) as client,
        client.websocket_connect(
            "/ws/stocks/600000.sh/bars?view=kline&period=day&adjust=raw"
        ) as socket,
    ):
        assert socket.receive_json() == {
            "type": "ready",
            "seq": 0,
            "symbol": "600000.SH",
            "view": "kline",
            "period": "day",
            "adjust": "raw",
        }
        source.release.set()
        messages = [socket.receive_json() for _ in range(3)]

    assert [message["seq"] for message in messages] == [1, 2, 3]
    assert [message["bar"]["close"] for message in messages] == [10.0, 10.2, 10.3]
    assert all(message["bar"]["dif"] == 1.0 for message in messages)
    assert all(message["indicators"]["rsi"]["value"] == [55.0] for message in messages)
    assert len(repo.calls[0][1]) == 1
    assert len(repo.calls[1][1]) == 1
    assert len(repo.calls[2][1]) == 2
    assert repo.calls[0][0] == "600000.sh"


def test_websocket_intraday_forwards_minute_bar_without_recalculation() -> None:
    source = _GatedSource([_minute()])
    repo = _RealtimeRepository()
    app = create_app(cast(Any, repo), static_dir="/nonexistent-dist", realtime_source=source)
    with (
        TestClient(app) as client,
        client.websocket_connect("/ws/stocks/600000.SH/bars?view=intraday&adjust=raw") as socket,
    ):
        assert socket.receive_json()["type"] == "ready"
        source.release.set()
        message = socket.receive_json()

    assert message["type"] == "bar"
    assert message["bar"]["time"] == "2026-11-14T09:31:00"
    assert message["bar_status"] == "forming"
    assert "indicators" not in message
    assert repo.calls == []


class _ResetHub:
    available = True
    reason = None

    def __init__(self) -> None:
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.queue.put_nowait({"type": "reset", "seq": 4, "reason": "sequence_gap"})
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    def subscribe(self, symbol: str, **_: str) -> asyncio.Queue[dict[str, Any]]:
        return self.queue

    def unsubscribe(self, symbol: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        assert queue is self.queue


def test_websocket_forwards_reset_and_manages_hub_lifespan() -> None:
    hub = _ResetHub()
    app = create_app(
        cast(Any, object()), static_dir="/nonexistent-dist", realtime_hub=cast(Any, hub)
    )
    with TestClient(app) as client, client.websocket_connect("/ws/stocks/600000.SH/bars") as socket:
        assert socket.receive_json()["type"] == "ready"
        assert socket.receive_json() == {
            "type": "reset",
            "seq": 4,
            "reason": "sequence_gap",
        }

    assert hub.started
    assert hub.stopped


def test_realtime_service_replaces_current_day_and_recalculates_indicators() -> None:
    raw = _daily()
    day = raw["date"].iloc[-1].isoformat()
    snapshots = [
        {
            "datetime": f"{day}T09:31:00",
            "open": 9.8,
            "high": 10.2,
            "low": 9.7,
            "close": 10.0,
            "volume": 100.0,
            "amount": 1000.0,
        },
        {
            "datetime": f"{day}T09:32:00",
            "open": 10.0,
            "high": 10.5,
            "low": 9.9,
            "close": 10.2,
            "volume": 200.0,
            "amount": 2100.0,
        },
    ]
    service = _KlineService(raw, _MemoryIndicatorStore())

    payload = service.realtime_bars("600000.SH", snapshots, "day", "raw")
    current = {
        "date": raw["date"].iloc[-1],
        "open": 9.8,
        "high": 10.5,
        "low": 9.7,
        "close": 10.2,
        "volume": 3.0,
        "amount": 3100.0,
    }
    expected_raw = pd.concat([raw.iloc[:-1], pd.DataFrame([current])], ignore_index=True)
    expected = build_kline(expected_raw, "600000.SH", adjust="raw", limit=1)[-1]

    assert payload["bar"] == expected
    assert payload["bar"]["volume"] == 3.0
    assert payload["bar"]["dif"] is not None
    assert payload["kline"][0]["time"] == day


def test_company_adapter_normalizes_fields_and_combines_sources(monkeypatch) -> None:
    cninfo = pd.DataFrame(
        [
            {
                "公司名称": "  上海浦东  发展银行股份有限公司 ",
                "法人代表": "  张  某 ",
                "董事长": " 李 某 ",
                "总经理": np.nan,
                "董事会秘书": " 王 某 ",
                "联系电话": " 021-123  456 ",
                "电子邮箱": "   ",
                "官方网站": np.nan,
                "注册地址": " 上海市  黄浦区 ",
                "主营业务": "巨潮主营",
                "经营范围": " 经营  范围 ",
                "机构简介": " 公司\n 简介 ",
            }
        ]
    )
    ths = pd.DataFrame([{"主营业务": "  同花顺  主营 ", "经营范围": "   "}])
    adapter = akshare_adapter.AkShareAdapter(min_interval=0)
    calls = []

    def call(function, **kwargs):
        calls.append((function, kwargs))
        if function is akshare_adapter.ak.stock_profile_cninfo:
            return cninfo
        if function is akshare_adapter.ak.stock_zyjs_ths:
            return ths
        raise AssertionError("unexpected external function")

    monkeypatch.setattr(adapter, "_call", call)

    result = adapter.fetch_company_profile("600000.SH")

    assert set(result["payload"]) == set(COMPANY_PROFILE_FIELDS)
    assert result["payload"] == {
        "full_name": "上海浦东 发展银行股份有限公司",
        "legal_representative": "张 某",
        "chairman": "李 某",
        "general_manager": None,
        "secretary": "王 某",
        "phone": "021-123 456",
        "email": None,
        "website": None,
        "registered_address": "上海市 黄浦区",
        "main_business": "同花顺 主营",
        "business_scope": "经营 范围",
        "introduction": "公司 简介",
    }
    assert result["source"] == "巨潮资讯、同花顺"
    assert result["warnings"] == []
    assert [kwargs["symbol"] for _, kwargs in calls] == ["600000", "600000"]


@pytest.mark.parametrize("failed_source", ["cninfo", "ths"])
def test_company_adapter_each_source_can_fail_independently(
    monkeypatch, failed_source: str
) -> None:
    adapter = akshare_adapter.AkShareAdapter(min_interval=0)

    def call(function, **_kwargs):
        if function is akshare_adapter.ak.stock_profile_cninfo:
            if failed_source == "cninfo":
                raise RuntimeError("巨潮不可用")
            return pd.DataFrame([{"公司名称": "缓存外新名称"}])
        if failed_source == "ths":
            raise RuntimeError("同花顺不可用")
        return pd.DataFrame([{"主营业务": "主营业务"}])

    monkeypatch.setattr(adapter, "_call", call)

    result = adapter.fetch_company_profile("600000.SH")

    assert len(result["warnings"]) == 1
    if failed_source == "cninfo":
        assert result["source"] == "同花顺"
        assert result["payload"]["full_name"] is None
        assert result["payload"]["main_business"] == "主营业务"
        assert "巨潮资讯" in result["warnings"][0]
    else:
        assert result["source"] == "巨潮资讯"
        assert result["payload"]["full_name"] == "缓存外新名称"
        assert result["payload"]["main_business"] is None
        assert "同花顺" in result["warnings"][0]


def test_company_adapter_treats_empty_frames_as_unavailable(monkeypatch) -> None:
    adapter = akshare_adapter.AkShareAdapter(min_interval=0)
    monkeypatch.setattr(adapter, "_call", lambda *_args, **_kwargs: pd.DataFrame())

    result = adapter.fetch_company_profile("600000.SH")

    assert result["source"] is None
    assert len(result["warnings"]) == 2
    assert all("有效公司资料" in warning for warning in result["warnings"])


_NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
_REPORT = (
    "2026Q3",
    date(2026, 10, 31),
    date(2026, 11, 2),
    100.0,
    20.0,
    1000.0,
    800.0,
    0.08,
    0.1,
    False,
    "akshare",
)


def _company_payload(**values: Any) -> dict[str, Any]:
    payload = dict.fromkeys(COMPANY_PROFILE_FIELDS)
    payload.update(values)
    return payload


class _F10Cursor:
    def __init__(self, conn: _F10Connection) -> None:
        self.conn = conn
        self.one = None
        self.all = []

    def __enter__(self) -> _F10Cursor:
        return self

    def __exit__(self, *_args) -> None:
        return None

    def execute(self, statement: str, params: tuple[Any, ...]) -> None:
        query = " ".join(statement.split())
        self.conn.queries.append((query, params))
        self.one = None
        self.all = []
        if "FROM stock WHERE symbol" in query:
            self.one = (
                params[0],
                "浦发银行",
                "SH",
                "主板",
                date(1999, 11, 10),
                "一九九九年十月初二",
                None,
            )
        elif "FROM financial_report" in query:
            self.all = [_REPORT]
        elif "FROM sw_industry_map" in query:
            eligible = [row for row in self.conn.industries if row[3] <= params[1]]
            if eligible:
                best = max(eligible, key=lambda row: row[3])
                # 查询列序：symbol, sw_code, sw_name, effective_date, parent_name, source
                self.one = (
                    best[0],
                    best[1],
                    best[2],
                    best[3],
                    best[4] if len(best) > 4 else None,
                    best[5] if len(best) > 5 else "sw",
                )
            else:
                self.one = None
        elif "FROM board_snapshot" in query:
            self.all = []
        elif "WITH latest_concept" in query:
            snapshots = [row[0] for row in self.conn.concepts]
            latest = max(snapshots) if snapshots else None
            names = sorted(
                row[2] for row in self.conn.concepts if row[0] == latest and row[1] == params[0]
            )
            self.all = [(latest, name) for name in names] if names else [(latest, None)]
        elif "SELECT payload, source, fetched_at" in query:
            if self.conn.fail_company_read:
                raise RuntimeError("缓存表不可用")
            cached = self.conn.company
            self.one = (
                (cached["payload"], cached["source"], cached["fetched_at"])
                if cached is not None
                else None
            )
        elif "INSERT INTO stock_company_profile" in query:
            if self.conn.fail_company_write:
                raise RuntimeError("磁盘只读")
            payload = getattr(params[1], "obj", params[1])
            self.conn.company = {
                "payload": payload,
                "source": params[2],
                "fetched_at": params[3],
            }
        else:  # pragma: no cover - 防止测试桩静默放过未知 SQL
            raise AssertionError(f"未支持的 SQL：{query}")

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.all


class _F10Connection:
    def __init__(
        self,
        *,
        company: dict[str, Any] | None = None,
        industries: list[tuple[Any, ...]] | None = None,
        concepts: list[tuple[date, str, str]] | None = None,
        fail_company_read: bool = False,
        fail_company_write: bool = False,
    ) -> None:
        self.company = company
        self.industries = (
            [
                ("600000.SH", "801010", "旧行业", date(2020, 1, 1)),
                ("600000.SH", "801780", "银行", date(2021, 1, 1)),
            ]
            if industries is None
            else industries
        )
        self.concepts = (
            [
                (date(2026, 11, 20), "600000.SH", "旧概念"),
                (date(2026, 11, 21), "000001.SZ", "其他股票概念"),
                (date(2026, 11, 21), "600000.SH", "证金持股"),
                (date(2026, 11, 21), "600000.SH", "中特估"),
            ]
            if concepts is None
            else concepts
        )
        self.fail_company_read = fail_company_read
        self.fail_company_write = fail_company_write
        self.queries = []
        self.transaction_commits = 0
        self.transaction_rollbacks = 0
        self.rollbacks = 0

    def cursor(self) -> _F10Cursor:
        return _F10Cursor(self)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        try:
            yield
        except Exception:
            self.transaction_rollbacks += 1
            raise
        else:
            self.transaction_commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


class _CompanyAdapter:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        self.calls = []

    def fetch_company_profile(self, symbol: str) -> dict[str, Any]:
        self.calls.append(symbol)
        return self.result


def _install_company_adapter(monkeypatch, result: dict[str, Any]) -> _CompanyAdapter:
    adapter = _CompanyAdapter(result)
    monkeypatch.setattr("quant.stock_detail.AkShareAdapter", lambda: adapter)
    return adapter


def _disable_company_requests(monkeypatch) -> None:
    def unexpected_request():
        raise AssertionError("新鲜缓存不应请求公司资料")

    monkeypatch.setattr("quant.stock_detail.AkShareAdapter", unexpected_request)


def _f10(conn: _F10Connection) -> dict[str, Any]:
    return StockDetailService(cast(Any, conn), ".").f10("600000.sh")


def test_f10_fresh_company_cache_and_latest_sector_snapshots(monkeypatch) -> None:
    cached_at = _NOW - timedelta(days=1)
    conn = _F10Connection(
        company={
            "payload": _company_payload(full_name="缓存公司", introduction="缓存简介"),
            "source": "巨潮资讯、同花顺",
            "fetched_at": cached_at,
        }
    )
    monkeypatch.setattr("quant.stock_detail._utc_now", lambda: _NOW)
    _disable_company_requests(monkeypatch)

    result = _f10(conn)

    assert result["profile"]["symbol"] == "600000.SH"
    assert result["latest"]["report_period"] == "2026Q3"
    assert result["latest"]["revenue"] == 100.0
    assert result["reports"] == [result["latest"]]
    assert result["ratio_unit"] == "小数（0.1 = 10%）"
    assert result["sectors"] == {
        "market_board": "主板",
        "sw_industry": {
            "code": "801780",
            "name": "银行",
            "parent_name": None,
            "effective_date": "2021-01-01",
        },
        "em_industry": None,
        "concept_snap_date": "2026-11-21",
        "concepts": ["中特估", "证金持股"],
    }
    assert result["company"]["full_name"] == "缓存公司"
    assert result["company"]["introduction"] == "缓存简介"
    assert result["company"]["source"] == "巨潮资讯、同花顺"
    assert result["company"]["fetched_at"] == cached_at.isoformat()
    assert result["warnings"] == []
    assert not any("INSERT INTO stock_company_profile" in query for query, _ in conn.queries)


def test_f10_does_not_reuse_old_concepts_when_stock_missing_from_latest_snapshot(
    monkeypatch,
) -> None:
    conn = _F10Connection(
        company={
            "payload": _company_payload(full_name="缓存公司"),
            "source": "巨潮资讯",
            "fetched_at": _NOW,
        },
        industries=[],
        concepts=[
            (date(2026, 11, 20), "600000.SH", "旧概念"),
            (date(2026, 11, 21), "000001.SZ", "其他股票概念"),
        ],
    )
    _disable_company_requests(monkeypatch)

    result = _f10(conn)

    assert result["sectors"]["sw_industry"] is None
    assert result["sectors"]["concept_snap_date"] == "2026-11-21"
    assert result["sectors"]["concepts"] == []


def test_f10_expired_cache_merges_partial_refresh_and_upserts(monkeypatch) -> None:
    old_time = _NOW - timedelta(days=8)
    conn = _F10Connection(
        company={
            "payload": _company_payload(
                full_name="旧名称", chairman="旧董事长", introduction="旧简介"
            ),
            "source": "巨潮资讯、同花顺",
            "fetched_at": old_time,
        }
    )
    monkeypatch.setattr("quant.stock_detail._utc_now", lambda: _NOW)
    adapter = _install_company_adapter(
        monkeypatch,
        {
            "payload": _company_payload(full_name="新名称"),
            "source": "巨潮资讯",
            "warnings": ["同花顺公司资料获取失败：不可用"],
        },
    )

    result = _f10(conn)

    assert adapter.calls == ["600000.SH"]
    assert result["company"]["full_name"] == "新名称"
    assert result["company"]["chairman"] == "旧董事长"
    assert result["company"]["introduction"] == "旧简介"
    assert result["company"]["source"] == "巨潮资讯"
    assert result["company"]["fetched_at"] == _NOW.isoformat()
    assert result["warnings"] == ["同花顺公司资料获取失败：不可用"]
    assert conn.company["payload"]["full_name"] == "新名称"
    assert conn.company["payload"]["chairman"] == "旧董事长"
    assert conn.company["fetched_at"] == _NOW
    assert conn.transaction_commits == 1
    assert result["latest"] == result["reports"][0]


@pytest.mark.parametrize("with_cache", [True, False])
def test_f10_complete_company_failure_degrades_without_losing_financials(
    monkeypatch, with_cache: bool
) -> None:
    old_time = _NOW - timedelta(days=9)
    cached = (
        {
            "payload": _company_payload(full_name="旧名称", phone="旧电话"),
            "source": "巨潮资讯",
            "fetched_at": old_time,
        }
        if with_cache
        else None
    )
    conn = _F10Connection(company=cached)
    monkeypatch.setattr("quant.stock_detail._utc_now", lambda: _NOW)
    _install_company_adapter(
        monkeypatch,
        {
            "payload": _company_payload(),
            "source": None,
            "warnings": ["巨潮资讯失败", "同花顺失败"],
        },
    )

    result = _f10(conn)

    if with_cache:
        assert result["company"]["full_name"] == "旧名称"
        assert result["company"]["phone"] == "旧电话"
        assert result["company"]["fetched_at"] == old_time.isoformat()
    else:
        assert result["company"] is None
    assert result["warnings"] == ["巨潮资讯失败", "同花顺失败"]
    assert result["latest"]["net_profit"] == 20.0
    assert len(result["reports"]) == 1
    assert conn.company is cached
    assert conn.transaction_commits == 0


def test_f10_company_cache_write_failure_keeps_new_company_and_financials(
    monkeypatch,
) -> None:
    conn = _F10Connection(fail_company_write=True)
    monkeypatch.setattr("quant.stock_detail._utc_now", lambda: _NOW)
    _install_company_adapter(
        monkeypatch,
        {
            "payload": _company_payload(full_name="新名称", main_business="主营业务"),
            "source": "巨潮资讯、同花顺",
            "warnings": [],
        },
    )

    result = _f10(conn)

    assert result["company"]["full_name"] == "新名称"
    assert result["company"]["main_business"] == "主营业务"
    assert result["latest"]["revenue"] == 100.0
    assert result["reports"][0]["net_profit"] == 20.0
    assert len(result["warnings"]) == 1
    assert "缓存写入失败" in result["warnings"][0]
    assert conn.rollbacks == 1
    assert conn.transaction_rollbacks == 1
    assert conn.company is None


def test_f10_company_cache_read_failure_does_not_break_other_sections(monkeypatch) -> None:
    conn = _F10Connection(fail_company_read=True)

    result = _f10(conn)

    assert result["company"] is None
    assert result["latest"]["revenue"] == 100.0
    assert result["sectors"]["market_board"] == "主板"
    assert "缓存读取失败" in result["warnings"][0]
    assert conn.rollbacks == 1
