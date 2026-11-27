"""K 线技术指标的 ClickHouse 缓存存储。"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Protocol, cast, runtime_checkable

import pandas as pd

INDICATOR_VALUE_COLUMNS = [
    "ma5",
    "ma10",
    "ma20",
    "ma60",
    "dif",
    "dea",
    "macd",
    "k",
    "d",
    "j",
    "rsi",
    "boll_mid",
    "boll_upper",
    "boll_lower",
]
INDICATOR_COLUMNS = ["date", *INDICATOR_VALUE_COLUMNS]
_STORAGE_COLUMNS = [
    "symbol",
    "trade_date",
    "adjust",
    "algorithm_version",
    "source_hash",
    *INDICATOR_VALUE_COLUMNS,
    "computed_at",
]
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CLICKHOUSE_COLUMNS = (
    "symbol LowCardinality(String)",
    "trade_date Date",
    "adjust LowCardinality(String)",
    "algorithm_version String",
    "source_hash String",
    *(f"{column} Nullable(Float64)" for column in INDICATOR_VALUE_COLUMNS),
    "computed_at DateTime64(6)",
)


class IndicatorStoreError(ValueError):
    """指标缓存配置不合法。"""


class IndicatorStoreUnavailable(RuntimeError):
    """ClickHouse 客户端不可用。"""


@runtime_checkable
class IndicatorStore(Protocol):
    def read(
        self,
        symbol: str,
        adjust: str,
        algorithm_version: str,
        source_hash: str,
    ) -> pd.DataFrame | None: ...

    def write(
        self,
        frame: pd.DataFrame,
        symbol: str,
        adjust: str,
        algorithm_version: str,
        source_hash: str,
    ) -> int: ...

    def close(self) -> None: ...


def _nullable_float(value: Any) -> float | None:
    return None if pd.isna(value) else float(value)


class ClickHouseIndicatorStore:
    """clickhouse-connect 可选依赖；所有读写异常均按缓存未命中降级。"""

    name = "clickhouse"

    def __init__(
        self,
        host: str = "localhost",
        port: int = 8123,
        database: str = "quant",
        user: str = "default",
        password: str = "",
        table: str = "indicator_daily",
        *,
        client: Any | None = None,
        secure: bool = False,
    ) -> None:
        for identifier in (database, table):
            if not _IDENTIFIER.match(identifier):
                raise IndicatorStoreError(f"非法 ClickHouse 标识符：{identifier!r}")
        self.host = host
        self.port = port
        self.database = database
        self.user = user
        self.password = password
        self.table = table
        self.secure = secure
        self._client = client
        self._schema_ready = False

    @property
    def qualified_table(self) -> str:
        return f"`{self.database}`.`{self.table}`"

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import clickhouse_connect
            except ImportError as exc:  # pragma: no cover - 环境相关
                raise IndicatorStoreUnavailable(
                    "未安装 clickhouse-connect，无法使用 ClickHouseIndicatorStore"
                ) from exc
            try:
                self._client = clickhouse_connect.get_client(
                    host=self.host,
                    port=self.port,
                    username=self.user,
                    password=self.password,
                    database=self.database,
                    secure=self.secure,
                )
            except Exception as exc:  # pragma: no cover - 连接相关
                raise IndicatorStoreUnavailable(f"ClickHouse 连接失败：{exc}") from exc
        if not self._schema_ready:
            columns = ",\n  ".join(_CLICKHOUSE_COLUMNS)
            self._client.command(
                f"CREATE TABLE IF NOT EXISTS {self.qualified_table} (\n  {columns}\n)"
                " ENGINE = ReplacingMergeTree(computed_at)"
                " ORDER BY (symbol, trade_date, adjust, algorithm_version, source_hash)"
            )
            self._schema_ready = True
        return self._client

    def read(
        self,
        symbol: str,
        adjust: str,
        algorithm_version: str,
        source_hash: str,
    ) -> pd.DataFrame | None:
        parameters = {
            "symbol": symbol,
            "adjust": adjust,
            "algorithm_version": algorithm_version,
            "source_hash": source_hash,
        }
        query = (
            f"SELECT trade_date, {', '.join(INDICATOR_VALUE_COLUMNS)} "
            f"FROM {self.qualified_table} FINAL "
            "WHERE symbol = {symbol:String} "
            "AND adjust = {adjust:String} "
            "AND algorithm_version = {algorithm_version:String} "
            "AND source_hash = {source_hash:String} "
            "ORDER BY trade_date"
        )
        try:
            result = self._get_client().query_df(query, parameters=parameters)
            if result is None or result.empty:
                return None
            result = result.rename(columns={"trade_date": "date"}).loc[:, INDICATOR_COLUMNS]
            result["date"] = pd.to_datetime(result["date"], errors="raise").dt.date
            for column in INDICATOR_VALUE_COLUMNS:
                values = cast(pd.Series, pd.to_numeric(result[column], errors="raise"))
                result[column] = values.astype("float64")
            return result.sort_values("date").reset_index(drop=True)
        except Exception:
            return None

    def write(
        self,
        frame: pd.DataFrame,
        symbol: str,
        adjust: str,
        algorithm_version: str,
        source_hash: str,
    ) -> int:
        try:
            if frame.empty:
                return 0
            normalized = frame.loc[:, INDICATOR_COLUMNS].copy()
            normalized["date"] = pd.to_datetime(normalized["date"], errors="raise").dt.date
            if normalized["date"].isna().any():
                return 0
            for column in INDICATOR_VALUE_COLUMNS:
                normalized[column] = pd.to_numeric(normalized[column], errors="raise")
            normalized = normalized.drop_duplicates(subset=["date"], keep="last")
            computed_at = datetime.now(UTC).replace(tzinfo=None)
            rows = []
            for trade_date, *values in normalized.itertuples(index=False, name=None):
                rows.append(
                    (
                        symbol,
                        trade_date,
                        adjust,
                        algorithm_version,
                        source_hash,
                        *(_nullable_float(value) for value in values),
                        computed_at,
                    )
                )
            self._get_client().insert(
                self.qualified_table,
                rows,
                column_names=_STORAGE_COLUMNS,
            )
            return len(rows)
        except Exception:
            return 0

    def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            self._client.close()
        self._client = None
        self._schema_ready = False


def create_indicator_store(
    settings: Any,
    client: Any | None = None,
) -> ClickHouseIndicatorStore | None:
    host = getattr(settings, "clickhouse_host", None)
    if not host:
        return None
    return ClickHouseIndicatorStore(
        host=str(host),
        port=int(getattr(settings, "clickhouse_port", 8123)),
        database=str(getattr(settings, "clickhouse_database", "quant")),
        user=str(getattr(settings, "clickhouse_user", "default")),
        password=str(getattr(settings, "clickhouse_password", "") or ""),
        table=str(getattr(settings, "clickhouse_indicator_table", "indicator_daily")),
        client=client,
        secure=bool(getattr(settings, "clickhouse_secure", False)),
    )


__all__ = [
    "INDICATOR_COLUMNS",
    "INDICATOR_VALUE_COLUMNS",
    "ClickHouseIndicatorStore",
    "IndicatorStore",
    "IndicatorStoreError",
    "IndicatorStoreUnavailable",
    "create_indicator_store",
]
