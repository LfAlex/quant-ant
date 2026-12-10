"""票 45 测试：分钟线存储契约（Parquet / ClickHouse）、Redis 缓存、工厂回退。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from quant.data.minute_store import (
    MINUTE_COLUMNS,
    ClickHouseMinuteStore,
    MinuteStoreError,
    ParquetMinuteStore,
    RedisMinuteCache,
    create_minute_store,
    empty_minute_frame,
    normalize_minute_frame,
    normalize_range,
    normalize_symbols,
)


def sample_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "datetime": "2026-10-26 09:31:00",
                "symbol": "600000.SH",
                "open": 10.0,
                "high": 10.1,
                "low": 9.9,
                "close": 10.05,
                "volume": 12000,
                "amount": 120600.0,
            },
            {
                "datetime": "2026-10-26 09:32:00",
                "symbol": "600000.SH",
                "open": 10.05,
                "high": 10.2,
                "low": 10.0,
                "close": 10.15,
                "volume": 8000,
                "amount": 81200.0,
            },
            {
                "datetime": "2026-10-26 09:31:00",
                "symbol": "000001.SZ",
                "open": 11.0,
                "high": 11.1,
                "low": 10.9,
                "close": 11.05,
                "volume": 3000,
                "amount": 33150.0,
            },
            {
                "datetime": "2026-10-27 09:31:00",
                "symbol": "600000.SH",
                "open": 10.2,
                "high": 10.3,
                "low": 10.1,
                "close": 10.25,
                "volume": 9000,
                "amount": 92250.0,
            },
        ]
    )


class FakeClickHouseClient:
    """以 pandas 过滤模拟 ClickHouse，仅用于契约测试。"""

    def __init__(self) -> None:
        self.rows: list[tuple] = []
        self.commands: list[str] = []
        self.inserts: list[tuple[str, list[str], int]] = []
        self.fail_commands = False
        self.closed = False

    def command(self, query: str, parameters: dict | None = None):
        if self.fail_commands:
            raise ConnectionError("clickhouse down")
        self.commands.append(query)
        return 1

    def insert(self, table: str, data: list[tuple], column_names: list[str] | None = None) -> None:
        self.inserts.append((table, list(column_names or []), len(data)))
        self.rows.extend(data)

    def query_df(self, query: str, parameters: dict | None = None) -> pd.DataFrame:
        params = parameters or {}
        frame = pd.DataFrame(self.rows, columns=MINUTE_COLUMNS)
        frame["datetime"] = pd.to_datetime(frame["datetime"])
        if "min(datetime)" in query:
            grouped = frame.groupby("symbol")["datetime"]
            return pd.DataFrame(
                {
                    "symbol": grouped.min().index,
                    "first_day": grouped.min().to_numpy(),
                    "last_day": grouped.max().to_numpy(),
                }
            )
        assert "ORDER BY symbol, datetime" in query
        if "symbols" in params:
            frame = frame[frame["symbol"].isin(params["symbols"])]
        if "start" in params:
            frame = frame[frame["datetime"] >= pd.Timestamp(params["start"])]
        if "end" in params:
            frame = frame[frame["datetime"] <= pd.Timestamp(params["end"])]
        return frame.reset_index(drop=True)

    def close(self) -> None:
        self.closed = True


class FakeRedis:
    def __init__(self, fail: bool = False) -> None:
        self.values: dict[str, bytes | int] = {}
        self.fail = fail
        self.setex_calls = 0

    def get(self, key: str):
        if self.fail:
            raise ConnectionError("redis down")
        return self.values.get(key)

    def setex(self, key: str, ttl: int, value: bytes) -> None:
        if self.fail:
            raise ConnectionError("redis down")
        self.setex_calls += 1
        self.values[key] = value

    def incr(self, key: str) -> int:
        if self.fail:
            raise ConnectionError("redis down")
        current = int(self.values.get(key, 0))
        self.values[key] = current + 1
        return current + 1


@pytest.fixture(params=["parquet", "clickhouse"])
def store(request, tmp_path):
    if request.param == "parquet":
        return ParquetMinuteStore(tmp_path)
    return ClickHouseMinuteStore(client=FakeClickHouseClient())


def test_roundtrip_and_types(store):
    assert store.write(sample_frame()) == 4
    frame = store.read()
    assert list(frame.columns) == MINUTE_COLUMNS
    assert len(frame) == 4
    assert frame["symbol"].tolist() == ["000001.SZ", "600000.SH", "600000.SH", "600000.SH"]
    for column in ("open", "high", "low", "close", "volume", "amount"):
        assert frame[column].dtype == "float64"
    assert frame.loc[frame["symbol"] == "600000.SH", "datetime"].is_monotonic_increasing


def test_filter_by_symbol_and_date(store):
    store.write(sample_frame())
    only = store.read(symbols="600000.sh")
    assert set(only["symbol"]) == {"600000.SH"}
    first_day = store.read(start=date(2026, 10, 26), end=date(2026, 10, 26))
    assert len(first_day) == 3
    assert first_day["datetime"].dt.date.unique().tolist() == [date(2026, 10, 26)]
    window = store.read(
        symbols=["000001.SZ"],
        start=datetime(2026, 10, 26, 9, 31),
        end=datetime(2026, 10, 26, 9, 31),
    )
    assert len(window) == 1
    assert store.read(start=date(2026, 10, 28)).empty


def test_missing_data_returns_empty(store):
    empty = store.read("600000.SH")
    assert empty.empty
    assert list(empty.columns) == MINUTE_COLUMNS
    assert empty["datetime"].dtype == "datetime64[ns]"
    assert store.read(symbols=[]).empty
    assert store.write(empty_minute_frame()) == 0


def test_duplicate_write_overwrites(store):
    store.write(sample_frame())
    update = sample_frame().head(1).assign(close=99.0)
    assert store.write(update) == 1
    frame = store.read(symbols="600000.SH", start=date(2026, 10, 26), end=date(2026, 10, 26))
    first = frame[frame["datetime"] == pd.Timestamp("2026-10-26 09:31:00")]
    assert len(first) == 1
    assert first["close"].iloc[0] == 99.0


def test_validation_errors(store):
    with pytest.raises(MinuteStoreError):
        store.write(pd.DataFrame({"datetime": ["2026-10-26"], "symbol": ["600000.SH"]}))
    with pytest.raises(MinuteStoreError):
        store.read(start=date(2026, 10, 27), end=date(2026, 10, 26))
    assert store.available() is True


def test_parquet_layout(tmp_path):
    store = ParquetMinuteStore(tmp_path)
    store.write(sample_frame())
    assert (tmp_path / "minute" / "date=2026-10-26" / "symbol=600000.SH.parquet").exists()
    assert (tmp_path / "minute" / "date=2026-10-27" / "symbol=600000.SH.parquet").exists()


def test_coverage_reports_cached_symbol_range(store):
    store.write(sample_frame())
    coverage = store.coverage(["600000.SH", "000001.SZ", "600519.SH"])
    assert coverage["600000.SH"] == (date(2026, 10, 26), date(2026, 10, 27))
    assert coverage["000001.SZ"] == (date(2026, 10, 26), date(2026, 10, 26))
    assert "600519.SH" not in coverage
    assert store.coverage(None)["600000.SH"] == (date(2026, 10, 26), date(2026, 10, 27))
    assert store.coverage([]) == {}


def test_clickhouse_sql_and_schema():
    client = FakeClickHouseClient()
    store = ClickHouseMinuteStore(client=client, database="quant", table="minute_bar")
    store.write(sample_frame())
    assert client.commands
    assert "CREATE TABLE IF NOT EXISTS `quant`.`minute_bar`" in client.commands[0]
    table, columns, count = client.inserts[0]
    assert table == "`quant`.`minute_bar`"
    assert columns == MINUTE_COLUMNS
    assert count == 4
    frame = store.read(symbols="600000.SH", start=date(2026, 10, 26), end=date(2026, 10, 26))
    assert len(frame) == 2
    assert store.available() is True
    store.close()
    assert client.closed is True


def test_clickhouse_rejects_bad_identifier():
    with pytest.raises(MinuteStoreError):
        ClickHouseMinuteStore(table="minute; drop table x")
    with pytest.raises(MinuteStoreError):
        ClickHouseMinuteStore(database="quant`; drop")


def test_normalize_helpers():
    assert normalize_symbols("600000.sh") == ["600000.SH"]
    assert normalize_symbols([" 000001.sz ", ""]) == ["000001.SZ"]
    assert normalize_symbols(None) is None
    lower, upper = normalize_range(date(2026, 10, 26), date(2026, 10, 26))
    assert lower == pd.Timestamp("2026-10-26 00:00:00")
    assert upper == pd.Timestamp("2026-10-26 23:59:59.999999")
    tz_frame = pd.DataFrame(
        [
            {
                "datetime": datetime(2026, 10, 26, 1, 31, tzinfo=UTC),
                "symbol": "600000.sh",
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "volume": 1,
                "amount": 1,
            }
        ]
    )
    normalized = normalize_minute_frame(tz_frame)
    assert normalized["symbol"].iloc[0] == "600000.SH"
    assert normalized["datetime"].iloc[0] == pd.Timestamp("2026-10-26 09:31:00")


def test_create_store_falls_back_to_parquet(tmp_path):
    settings = SimpleNamespace(data_dir=tmp_path, clickhouse_host=None, redis_url=None)
    store = create_minute_store(settings)
    assert isinstance(store, ParquetMinuteStore)

    failing = SimpleNamespace(data_dir=tmp_path, clickhouse_host="127.0.0.1", redis_url=None)
    fallback = create_minute_store(failing, clickhouse_client=FakeClickHouseClient())
    assert isinstance(fallback, ClickHouseMinuteStore)  # 注入客户端时可用则选 ClickHouse

    down = FakeClickHouseClient()
    down.fail_commands = True
    broken = create_minute_store(failing, clickhouse_client=down)
    assert isinstance(broken, ParquetMinuteStore)


def test_create_store_prefers_clickhouse(tmp_path):
    settings = SimpleNamespace(
        data_dir=tmp_path,
        clickhouse_host="127.0.0.1",
        clickhouse_port=8123,
        clickhouse_database="quant",
        clickhouse_user="default",
        clickhouse_password="",
        clickhouse_minute_table="minute_bar",
        redis_url=None,
    )
    client = FakeClickHouseClient()
    store = create_minute_store(settings, clickhouse_client=client)
    assert isinstance(store, ClickHouseMinuteStore)
    store.write(sample_frame())
    assert store.read("600000.SH").shape[0] == 3


def test_redis_cache_hit_and_invalidation(tmp_path, monkeypatch):
    parquet = ParquetMinuteStore(tmp_path)
    calls: list[int] = []
    original_read = parquet.read

    def spy(*args, **kwargs):
        calls.append(1)
        return original_read(*args, **kwargs)

    monkeypatch.setattr(parquet, "read", spy)
    redis = FakeRedis()
    cached = RedisMinuteCache(parquet, "redis://localhost:6379/0", client=redis)
    assert cached.write(sample_frame()) == 4
    first = cached.read("600000.SH")
    second = cached.read("600000.SH")
    assert len(calls) == 1
    pd.testing.assert_frame_equal(first, second)
    assert redis.setex_calls == 1

    cached.write(sample_frame().head(1).assign(close=1.23))
    cached.read("600000.SH")
    assert len(calls) == 2


def test_redis_failure_degrades(tmp_path):
    parquet = ParquetMinuteStore(tmp_path)
    parquet.write(sample_frame())
    cached = RedisMinuteCache(parquet, "redis://localhost:6379/0", client=FakeRedis(fail=True))
    frame = cached.read("600000.SH")
    assert len(frame) == 3
    assert cached.write(sample_frame().head(1)) == 1
    assert cached.available() is True


def test_pure_date_string_end_covers_whole_day(tmp_path):
    """回归：`"2026-10-26"` 作为 end 曾被当成 00:00:00，整日分钟线被静默过滤。"""
    lower, upper = normalize_range("2026-10-26", "2026-10-26")
    assert (lower.hour, upper.hour, upper.minute, upper.second) == (0, 23, 59, 59)

    store = ParquetMinuteStore(tmp_path)
    store.write(sample_frame())
    assert len(store.read(symbols=["600000.SH"], start="2026-10-26", end="2026-10-26")) == 2


def test_datetime_string_end_is_not_widened(tmp_path):
    store = ParquetMinuteStore(tmp_path)
    store.write(sample_frame())
    frame = store.read(
        symbols=["600000.SH"], start="2026-10-26 09:31:30", end="2026-10-26 09:31:59"
    )
    assert frame.empty


def test_to_sina_symbol_and_validation():
    from quant.data.ingestion.minutes_parse import to_sina_symbol

    assert to_sina_symbol("600519.SH") == "sh600519"
    assert to_sina_symbol("000001.SZ") == "sz000001"
    with pytest.raises(ValueError, match="交易所后缀"):
        to_sina_symbol("600519")


def test_parse_sina_minutes_normalizes_contract():
    from quant.data.ingestion.minutes_parse import parse_sina_minutes

    raw = pd.DataFrame(
        {
            "day": ["2026-10-30 09:31:00", "2026-10-30 09:32:00", "bad-time"],
            "open": ["1307.06", "1307.70", "1"],
            "high": ["1307.72", "1308.92", "1"],
            "low": ["1307.03", "1307.70", "1"],
            "close": ["1307.72", "1308.80", "1"],
            "volume": ["4700", "11455", "1"],
            "amount": ["6144442.96", "14984361.94", "1"],
        }
    )
    frame = parse_sina_minutes(raw, "600519.SH")

    assert list(frame.columns) == MINUTE_COLUMNS
    assert len(frame) == 2  # 时间不可解析的 bar 丢弃
    assert frame["symbol"].unique().tolist() == ["600519.SH"]
    assert frame["volume"].dtype == "float64" and frame["volume"].iloc[0] == 4700.0
    assert frame["datetime"].is_monotonic_increasing


def test_parse_sina_minutes_missing_column_raises():
    from quant.data.ingestion.minutes_parse import parse_sina_minutes

    with pytest.raises(ValueError, match="缺列"):
        parse_sina_minutes(pd.DataFrame({"day": ["2026-10-30 09:31:00"]}), "600519.SH")


def _minute_frame(day: str, symbol: str = "600519.SH", bars: int = 3) -> pd.DataFrame:
    stamps = pd.date_range(f"{day} 09:31", periods=bars, freq="min")
    return pd.DataFrame(
        {
            "datetime": stamps,
            "symbol": symbol,
            "open": 10.0,
            "high": 10.5,
            "low": 9.8,
            "close": 10.2,
            "volume": 1000.0,
            "amount": 10200.0,
        }
    )


def test_ingest_minute_bars_writes_and_collects_dates(tmp_path):
    from quant.data.minutes import ingest_minute_bars

    store = ParquetMinuteStore(tmp_path)
    result = ingest_minute_bars(
        store,
        ["600519.SH", "000001.SZ"],
        start=date(2026, 10, 30),
        end=date(2026, 10, 30),
        workers=2,
        min_interval=0.0,
        fetch=lambda symbol, period: _minute_frame("2026-10-30", symbol),
    )
    assert (result.ok, result.rows, result.dates) == (2, 6, [date(2026, 10, 30)])
    assert store.read(start="2026-10-30", end="2026-10-30").shape[0] == 6


def test_ingest_minute_bars_isolates_failures_and_window(tmp_path):
    from quant.data.minutes import ingest_minute_bars

    def fetch(symbol: str, period: str) -> pd.DataFrame:
        if symbol == "600002.SH":
            raise RuntimeError("sina 断连")
        if symbol == "600003.SH":
            return _minute_frame("2026-10-29", symbol)  # 窗口外
        if symbol == "600004.SH":
            return empty_minute_frame()
        return _minute_frame("2026-10-30", symbol)

    result = ingest_minute_bars(
        ParquetMinuteStore(tmp_path),
        ["600001.SH", "600002.SH", "600003.SH", "600004.SH"],
        start=date(2026, 10, 30),
        end=date(2026, 10, 30),
        workers=1,
        min_interval=0.0,
        fetch=fetch,
    )
    assert result.ok == 1
    assert result.empty == ["600003.SH", "600004.SH"]
    assert list(result.failures) == ["600002.SH"]


def test_baostock_fetch_historical_five_minutes_preserves_share_volume(monkeypatch):
    from quant.data.ingestion.baostock_adapter import BaostockAdapter

    fields = ["date", "time", "code", "open", "high", "low", "close", "volume", "amount"]
    rows = [
        ["2026-11-20", "20261120093500000", "sh.600519", "10", "11", "9", "10.5", "4700", "49350"],
        [
            "2026-11-20",
            "20261120094000000",
            "sh.600519",
            "10.5",
            "12",
            "10",
            "11.5",
            "5300",
            "60950",
        ],
    ]

    class Result:
        error_code = "0"
        error_msg = ""

        def __init__(self):
            self.fields = fields
            self.index = -1

        def next(self):
            self.index += 1
            return self.index < len(rows)

        def get_row_data(self):
            return rows[self.index]

    calls = []

    def call(fn, **kwargs):
        calls.append(kwargs)
        return Result()

    adapter = BaostockAdapter()
    monkeypatch.setattr(adapter, "_call", call)
    frame = adapter.fetch_minutes("600519.SH", date(2026, 11, 20), date(2026, 11, 20))

    assert calls[0]["frequency"] == "5"
    assert calls[0]["adjustflag"] == "3"
    assert list(frame.columns) == MINUTE_COLUMNS
    assert frame["datetime"].tolist() == list(
        pd.date_range("2026-11-20 09:35", periods=2, freq="5min")
    )
    assert frame["volume"].tolist() == [4700.0, 5300.0]
    assert frame["close"].tolist() == [10.5, 11.5]


@pytest.mark.parametrize(
    ("period", "count"), [("1", 240), ("5", 48), ("10", 24), ("15", 16), ("30", 8), ("60", 4)]
)
def test_aggregate_minute_periods_respect_sessions(period, count):
    from quant.data.minutes import aggregate_minute_bars

    stamps = pd.date_range("2026-11-20 09:31", periods=120, freq="min").append(
        pd.date_range("2026-11-20 13:01", periods=120, freq="min")
    )
    frame = pd.concat([_minute_frame("2026-11-20", bars=1)] * len(stamps), ignore_index=True)
    frame["datetime"] = stamps

    result = aggregate_minute_bars(frame, period)

    assert len(result) == count
    assert result["volume"].sum() == 240_000
    assert not any(
        pd.Timestamp("2026-11-20 11:30") < stamp < pd.Timestamp("2026-11-20 13:00")
        for stamp in result["datetime"]
    )


def test_aggregate_five_to_ten_minutes_ohlcv_and_no_cross_day():
    from quant.data.minutes import aggregate_minute_bars

    stamps = pd.DatetimeIndex(
        [
            "2026-11-20 09:35",
            "2026-11-20 09:40",
            "2026-11-20 11:25",
            "2026-11-20 11:30",
            "2026-11-20 13:05",
            "2026-11-20 13:10",
            "2026-11-21 09:35",
        ]
    )
    frame = pd.concat([_minute_frame("2026-11-20", bars=1)] * len(stamps), ignore_index=True)
    frame["datetime"] = stamps
    frame["open"] = [10, 11, 12, 13, 14, 15, 20]
    frame["high"] = [11, 13, 14, 15, 16, 17, 21]
    frame["low"] = [9, 10, 11, 12, 13, 14, 19]
    frame["close"] = [12, 12.5, 13.5, 14.5, 15.5, 16.5, 20.5]
    frame["volume"] = 1000

    result = aggregate_minute_bars(frame, "10")

    assert result["datetime"].tolist() == [
        pd.Timestamp("2026-11-20 09:40"),
        pd.Timestamp("2026-11-20 11:30"),
        pd.Timestamp("2026-11-20 13:10"),
        pd.Timestamp("2026-11-21 09:40"),
    ]
    first = result.iloc[0]
    assert (first["open"], first["high"], first["low"], first["close"]) == (10, 13, 9, 12.5)
    assert first["volume"] == 2000
    assert result["volume"].sum() == 7000


class _RecordingCursor:
    def __init__(self, rows):
        self._rows = rows
        self.sql = ""
        self.params = None

    def execute(self, sql, params=None):
        self.sql = sql
        self.params = params

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _RecordingConn:
    def __init__(self, rows):
        self.cursor_obj = _RecordingCursor(rows)

    def cursor(self):
        return self.cursor_obj


def test_minute_ingest_candidates_include_pending_confirmation_day():
    """今天要确认的标的来自上一个条件日，不是今天的榜单——差一天就会漏采分钟线。"""
    from scripts.ingest_minutes import _candidate_symbols

    trade_day = date(2026, 10, 30)
    conn = _RecordingConn([("000333.SZ",), ("600900.SH",)])
    symbols = _candidate_symbols(conn, trade_day)

    assert symbols == ["000333.SZ", "600900.SH"]
    assert "next_day_confirm" in conn.cursor_obj.sql
    assert "WHERE trade_date < %s" in conn.cursor_obj.sql
    assert conn.cursor_obj.params == (trade_day, trade_day, trade_day)
