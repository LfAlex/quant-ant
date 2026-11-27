from __future__ import annotations

import sys
from types import SimpleNamespace

import pandas as pd

from quant.data.indicator_store import (
    INDICATOR_COLUMNS,
    INDICATOR_VALUE_COLUMNS,
    ClickHouseIndicatorStore,
    create_indicator_store,
)

_STORAGE_COLUMNS = [
    "symbol",
    "trade_date",
    "adjust",
    "algorithm_version",
    "source_hash",
    *INDICATOR_VALUE_COLUMNS,
    "computed_at",
]
_KEY = ("600000.SH", "qfq", "v1", "hash-a")


def sample_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": ["2026-01-03", "2026-01-02"],
            **{
                column: [float(index + 1), None]
                for index, column in enumerate(INDICATOR_VALUE_COLUMNS)
            },
            "ignored": ["not", "stored"],
        }
    )


class FakeClickHouseClient:
    def __init__(self) -> None:
        self.rows: list[tuple] = []
        self.commands: list[str] = []
        self.queries: list[str] = []
        self.inserts: list[tuple[str, list[str], int]] = []
        self.fail_commands = False
        self.fail_insert = False
        self.fail_query = False
        self.closed = False

    def command(self, query: str) -> int:
        if self.fail_commands:
            raise ConnectionError("clickhouse down")
        self.commands.append(query)
        return 1

    def insert(
        self,
        table: str,
        data: list[tuple],
        column_names: list[str] | None = None,
    ) -> None:
        if self.fail_insert:
            raise ConnectionError("insert failed")
        assert column_names == _STORAGE_COLUMNS
        self.inserts.append((table, list(column_names or []), len(data)))
        self.rows.extend(data)

    def query_df(self, query: str, parameters: dict | None = None) -> pd.DataFrame:
        if self.fail_query:
            raise ConnectionError("query failed")
        self.queries.append(query)
        params = parameters or {}
        records = [dict(zip(_STORAGE_COLUMNS, row, strict=True)) for row in self.rows]
        for key in ("symbol", "adjust", "algorithm_version", "source_hash"):
            records = [record for record in records if record[key] == params[key]]
        return pd.DataFrame(
            [
                [record["trade_date"], *(record[column] for column in INDICATOR_VALUE_COLUMNS)]
                for record in records
            ],
            columns=["trade_date", *INDICATOR_VALUE_COLUMNS],
        )

    def close(self) -> None:
        self.closed = True


def test_ddl_and_roundtrip() -> None:
    client = FakeClickHouseClient()
    store = ClickHouseIndicatorStore(client=client, database="quant", table="indicator_cache")

    assert store.write(sample_frame(), *_KEY) == 2
    assert len(client.commands) == 1
    ddl = client.commands[0]
    assert "CREATE TABLE IF NOT EXISTS `quant`.`indicator_cache`" in ddl
    assert "ENGINE = ReplacingMergeTree(computed_at)" in ddl
    assert "ma5 Nullable(Float64)" in ddl
    assert "boll_lower Nullable(Float64)" in ddl
    assert "computed_at DateTime64" in ddl
    assert "ORDER BY (symbol, trade_date, adjust, algorithm_version, source_hash)" in ddl
    assert client.inserts[0] == ("`quant`.`indicator_cache`", _STORAGE_COLUMNS, 2)

    frame = store.read(*_KEY)
    assert frame is not None
    assert list(frame.columns) == INDICATOR_COLUMNS
    assert frame["date"].is_monotonic_increasing
    assert frame["date"].astype(str).tolist() == ["2026-01-02", "2026-01-03"]
    assert pd.isna(frame.loc[0, "ma5"])
    assert frame.loc[1, "ma5"] == 1.0
    assert frame.loc[1, "boll_lower"] == 14.0
    assert " FINAL " in client.queries[0]
    assert len(client.commands) == 1

    store.close()
    assert client.closed is True


def test_read_without_records_returns_none() -> None:
    store = ClickHouseIndicatorStore(client=FakeClickHouseClient())
    assert store.read(*_KEY) is None


def test_full_version_key_filters_source_hash_and_algorithm_version() -> None:
    client = FakeClickHouseClient()
    store = ClickHouseIndicatorStore(client=client)
    store.write(sample_frame().head(1).assign(ma5=11.0), "600000.SH", "qfq", "v1", "hash-a")
    store.write(sample_frame().head(1).assign(ma5=22.0), "600000.SH", "qfq", "v2", "hash-a")
    store.write(sample_frame().head(1).assign(ma5=33.0), "600000.SH", "qfq", "v1", "hash-b")

    current = store.read("600000.SH", "qfq", "v1", "hash-a")
    new_version = store.read("600000.SH", "qfq", "v2", "hash-a")
    new_source = store.read("600000.SH", "qfq", "v1", "hash-b")
    assert current is not None and current["ma5"].tolist() == [11.0]
    assert new_version is not None and new_version["ma5"].tolist() == [22.0]
    assert new_source is not None and new_source["ma5"].tolist() == [33.0]
    assert store.read("600000.SH", "qfq", "v3", "hash-a") is None
    assert store.read("600000.SH", "qfq", "v1", "hash-c") is None


def test_ddl_read_and_write_failures_degrade() -> None:
    client = FakeClickHouseClient()
    client.fail_commands = True
    store = ClickHouseIndicatorStore(client=client)
    assert store.read(*_KEY) is None
    assert store.write(sample_frame(), *_KEY) == 0

    client = FakeClickHouseClient()
    client.fail_insert = True
    store = ClickHouseIndicatorStore(client=client)
    assert store.write(sample_frame(), *_KEY) == 0

    client = FakeClickHouseClient()
    client.fail_query = True
    store = ClickHouseIndicatorStore(client=client)
    assert store.read(*_KEY) is None
    assert store.write(pd.DataFrame({"date": ["2026-01-02"]}), *_KEY) == 0


def test_connection_failure_degrades(monkeypatch) -> None:
    def fail_get_client(**kwargs) -> None:
        raise ConnectionError(f"cannot connect: {kwargs['host']}")

    monkeypatch.setitem(
        sys.modules,
        "clickhouse_connect",
        SimpleNamespace(get_client=fail_get_client),
    )
    store = ClickHouseIndicatorStore(host="unavailable")
    assert store.read(*_KEY) is None
    assert store.write(sample_frame(), *_KEY) == 0


def test_factory_respects_configuration() -> None:
    assert create_indicator_store(SimpleNamespace(clickhouse_host=None)) is None

    client = FakeClickHouseClient()
    settings = SimpleNamespace(
        clickhouse_host="127.0.0.1",
        clickhouse_port=9000,
        clickhouse_database="research",
        clickhouse_user="reader",
        clickhouse_password="secret",
        clickhouse_indicator_table="kline_indicator",
        clickhouse_secure=True,
    )
    store = create_indicator_store(settings, client=client)
    assert isinstance(store, ClickHouseIndicatorStore)
    assert store.host == "127.0.0.1"
    assert store.port == 9000
    assert store.database == "research"
    assert store.user == "reader"
    assert store.password == "secret"
    assert store.table == "kline_indicator"
    assert store.secure is True
