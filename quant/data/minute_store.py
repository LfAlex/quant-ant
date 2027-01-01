"""分钟线存储抽象：ClickHouse 主存 + Parquet 回退（票 45）。

两种实现遵循同一契约：
- 写入按 (symbol, datetime) 去重，后写覆盖先写；
- 读取按标的与时间区间过滤，缺失返回空表而非异常；
- volume 统一为“股”，全部数值列统一 float64；
- ``available()`` 只做探测，不抛异常。
"""

from __future__ import annotations

import hashlib
import io
import json
import re
from collections.abc import Sequence
from contextlib import suppress
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

import pandas as pd
from loguru import logger

from quant.core.numeric import numeric_series

MINUTE_COLUMNS = ["datetime", "symbol", "open", "high", "low", "close", "volume", "amount"]
_NUMERIC_COLUMNS = ["open", "high", "low", "close", "volume", "amount"]
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TIME_PATTERN = re.compile(r"\d{1,2}:\d{2}")
_TIMEZONE = "Asia/Shanghai"


class MinuteStoreError(ValueError):
    """分钟线数据不满足存储契约。"""


class MinuteStoreUnavailable(RuntimeError):
    """ClickHouse 客户端不可用（未安装依赖或连接失败）。"""


@runtime_checkable
class MinuteStore(Protocol):
    name: str

    def write(self, frame: pd.DataFrame) -> int: ...

    def read(
        self,
        symbols: Sequence[str] | str | None = None,
        start: date | datetime | str | None = None,
        end: date | datetime | str | None = None,
    ) -> pd.DataFrame: ...

    def available(self) -> bool: ...

    def close(self) -> None: ...


def empty_minute_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "datetime": pd.Series(dtype="datetime64[ns]"),
            "symbol": pd.Series(dtype="object"),
            **{column: pd.Series(dtype="float64") for column in _NUMERIC_COLUMNS},
        }
    ).reindex(columns=MINUTE_COLUMNS)


def normalize_symbols(symbols: Sequence[str] | str | None) -> list[str] | None:
    if symbols is None:
        return None
    values = [symbols] if isinstance(symbols, str) else list(symbols)
    return [str(symbol).strip().upper() for symbol in values if str(symbol).strip()]


def normalize_minute_frame(frame: pd.DataFrame) -> pd.DataFrame:
    missing = [column for column in MINUTE_COLUMNS if column not in frame.columns]
    if missing:
        raise MinuteStoreError(f"分钟线缺少列：{missing}")
    result = frame.loc[:, MINUTE_COLUMNS].copy()
    if result.empty:
        return empty_minute_frame()
    datetimes = pd.to_datetime(result["datetime"], errors="raise")
    if isinstance(datetimes.dtype, pd.DatetimeTZDtype):
        datetimes = datetimes.dt.tz_convert(_TIMEZONE).dt.tz_localize(None)
    result["datetime"] = datetimes
    result["symbol"] = result["symbol"].astype(str).str.strip().str.upper()
    for column in _NUMERIC_COLUMNS:
        result[column] = numeric_series(result[column], errors="raise").astype("float64")
    return (
        result.drop_duplicates(subset=["symbol", "datetime"], keep="last")
        .sort_values(["symbol", "datetime"])
        .reset_index(drop=True)
    )


def _format_bound(value: date | datetime | str, *, end: bool) -> pd.Timestamp:
    timestamp = pd.Timestamp(value).as_unit("ns")
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_convert(_TIMEZONE).tz_localize(None)
    # 纯日期（date 对象或不带 HH:MM 的字符串）的 end 边界取当天最后一刻；
    # 只看 isinstance 会把 "2026-10-30" 当成 00:00:00，整日数据被静默过滤掉。
    is_date_only = isinstance(value, date) and not isinstance(value, datetime)
    if isinstance(value, str):
        is_date_only = _TIME_PATTERN.search(value) is None
    if is_date_only and end:
        timestamp = timestamp.replace(hour=23, minute=59, second=59, microsecond=999999)
    if timestamp is pd.NaT:
        raise ValueError("缺少时间边界")
    return cast(pd.Timestamp, timestamp)


def normalize_range(
    start: date | datetime | str | None,
    end: date | datetime | str | None,
) -> tuple[pd.Timestamp | None, pd.Timestamp | None]:
    lower = _format_bound(start, end=False) if start is not None else None
    upper = _format_bound(end, end=True) if end is not None else None
    if lower is not None and upper is not None and lower > upper:
        raise MinuteStoreError(f"起始时间 {start} 晚于结束时间 {end}")
    return lower, upper


def _filter_frame(
    frame: pd.DataFrame,
    symbols: list[str] | None,
    lower: pd.Timestamp | None,
    upper: pd.Timestamp | None,
) -> pd.DataFrame:
    if frame.empty:
        return empty_minute_frame()
    result = frame
    if symbols is not None:
        result = cast(pd.DataFrame, result[result["symbol"].isin(symbols)])
    if lower is not None:
        result = cast(pd.DataFrame, result[result["datetime"] >= lower])
    if upper is not None:
        result = cast(pd.DataFrame, result[result["datetime"] <= upper])
    if result.empty:
        return empty_minute_frame()
    return (
        result.drop_duplicates(subset=["symbol", "datetime"], keep="last")
        .sort_values(["symbol", "datetime"])
        .reset_index(drop=True)
    )


class ParquetMinuteStore:
    """按 date=YYYY-MM-DD/symbol=XXXXXX.XX.parquet 分区的回退实现。"""

    name = "parquet"

    def __init__(self, data_dir: Path | str) -> None:
        self.root = Path(data_dir) / "minute"

    def _date_dirs(
        self, lower: pd.Timestamp | None, upper: pd.Timestamp | None
    ) -> list[tuple[date, Path]]:
        if not self.root.exists():
            return []
        result: list[tuple[date, Path]] = []
        for path in sorted(self.root.glob("date=*")):
            try:
                day = date.fromisoformat(path.name.removeprefix("date="))
            except ValueError:
                continue
            if lower is not None and day < lower.date():
                continue
            if upper is not None and day > upper.date():
                continue
            result.append((day, path))
        return result

    def write(self, frame: pd.DataFrame) -> int:
        normalized = normalize_minute_frame(frame)
        if normalized.empty:
            return 0
        for key, part in normalized.groupby([normalized["datetime"].dt.date, "symbol"], sort=True):
            day, symbol = cast(tuple[date, str], key)
            path = self.root / f"date={day.isoformat()}" / f"symbol={symbol}.parquet"
            path.parent.mkdir(parents=True, exist_ok=True)
            merged = part
            if path.exists():
                merged = pd.concat([pd.read_parquet(path), part], ignore_index=True)
            merged = (
                merged.drop_duplicates(subset=["datetime"], keep="last")
                .sort_values("datetime")
                .reset_index(drop=True)
            )
            merged.to_parquet(path, index=False)
        return len(normalized)

    def read(
        self,
        symbols: Sequence[str] | str | None = None,
        start: date | datetime | str | None = None,
        end: date | datetime | str | None = None,
    ) -> pd.DataFrame:
        lower, upper = normalize_range(start, end)
        wanted = normalize_symbols(symbols)
        if wanted == []:
            return empty_minute_frame()
        frames: list[pd.DataFrame] = []
        for _, date_dir in self._date_dirs(lower, upper):
            paths = (
                [date_dir / f"symbol={symbol}.parquet" for symbol in wanted]
                if wanted is not None
                else sorted(date_dir.glob("symbol=*.parquet"))
            )
            for path in paths:
                if path.exists():
                    frames.append(pd.read_parquet(path))
        if not frames:
            return empty_minute_frame()
        combined = normalize_minute_frame(pd.concat(frames, ignore_index=True))
        return _filter_frame(combined, wanted, lower, upper)

    def coverage(self, symbols: Sequence[str] | str | None) -> dict[str, tuple[date, date]]:
        """返回各标的已落盘分钟的起止日期；symbols 为 None 时扫描全部标的。"""
        wanted = normalize_symbols(symbols)
        if wanted == []:
            return {}
        wanted_set = set(wanted) if wanted is not None else None
        result: dict[str, tuple[date, date]] = {}
        for day, directory in self._date_dirs(None, None):
            if wanted_set is None:
                names = [
                    path.stem.removeprefix("symbol=") for path in directory.glob("symbol=*.parquet")
                ]
            else:
                names = [
                    symbol
                    for symbol in wanted_set
                    if (directory / f"symbol={symbol}.parquet").exists()
                ]
            for symbol in names:
                first, last = result.get(symbol, (day, day))
                result[symbol] = (min(first, day), max(last, day))
        return result

    def available(self) -> bool:
        return True

    def close(self) -> None:  # pragma: no cover - 无资源可释放
        return None


_CLICKHOUSE_COLUMNS = (
    "datetime DateTime('Asia/Shanghai')",
    "symbol LowCardinality(String)",
    "open Float64",
    "high Float64",
    "low Float64",
    "close Float64",
    "volume Float64",
    "amount Float64",
)


class ClickHouseMinuteStore:
    """clickhouse-connect 可选依赖；客户端可注入以便测试。"""

    name = "clickhouse"

    def __init__(
        self,
        host: str = "localhost",
        port: int = 8123,
        database: str = "quant",
        user: str = "default",
        password: str = "",
        table: str = "minute_bar",
        *,
        client: Any | None = None,
        secure: bool = False,
    ) -> None:
        for identifier in (database, table):
            if not _IDENTIFIER.match(identifier):
                raise MinuteStoreError(f"非法 ClickHouse 标识符：{identifier!r}")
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
                raise MinuteStoreUnavailable(
                    "未安装 clickhouse-connect，无法使用 ClickHouseMinuteStore"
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
                raise MinuteStoreUnavailable(f"ClickHouse 连接失败：{exc}") from exc
        if not self._schema_ready:
            columns = ",\n  ".join(_CLICKHOUSE_COLUMNS)
            self._client.command(
                f"CREATE TABLE IF NOT EXISTS {self.qualified_table} (\n  {columns}\n)"
                " ENGINE = MergeTree PARTITION BY toYYYYMM(datetime) ORDER BY (symbol, datetime)"
            )
            self._schema_ready = True
        return self._client

    def write(self, frame: pd.DataFrame) -> int:
        normalized = normalize_minute_frame(frame)
        if normalized.empty:
            return 0
        rows = [
            (
                stamp.to_pydatetime(),
                symbol,
                float(open_price),
                float(high),
                float(low),
                float(close),
                float(volume),
                float(amount),
            )
            for stamp, symbol, open_price, high, low, close, volume, amount in normalized[
                MINUTE_COLUMNS
            ].itertuples(index=False, name=None)
        ]
        self._get_client().insert(self.qualified_table, rows, column_names=MINUTE_COLUMNS)
        return len(rows)

    def read(
        self,
        symbols: Sequence[str] | str | None = None,
        start: date | datetime | str | None = None,
        end: date | datetime | str | None = None,
    ) -> pd.DataFrame:
        lower, upper = normalize_range(start, end)
        wanted = normalize_symbols(symbols)
        if wanted == []:
            return empty_minute_frame()
        conditions = ["1 = 1"]
        parameters: dict[str, Any] = {}
        if wanted is not None:
            conditions.append("symbol IN {symbols:Array(String)}")
            parameters["symbols"] = wanted
        if lower is not None:
            conditions.append("datetime >= {start:DateTime}")
            parameters["start"] = lower.to_pydatetime()
        if upper is not None:
            conditions.append("datetime <= {end:DateTime}")
            parameters["end"] = upper.to_pydatetime()
        query = (
            f"SELECT {', '.join(MINUTE_COLUMNS)} FROM {self.qualified_table}"
            f" WHERE {' AND '.join(conditions)} ORDER BY symbol, datetime"
        )
        result = self._get_client().query_df(query, parameters=parameters)
        if result is None or result.empty:
            return empty_minute_frame()
        return _filter_frame(normalize_minute_frame(result), wanted, lower, upper)

    def coverage(self, symbols: Sequence[str] | str | None) -> dict[str, tuple[date, date]]:
        """按标的分组返回分钟数据起止日期；symbols 为 None 时返回全部标的。"""
        wanted = normalize_symbols(symbols)
        if wanted == []:
            return {}
        parameters: dict[str, Any] = {}
        condition = ""
        if wanted is not None:
            condition = " WHERE symbol IN {symbols:Array(String)}"
            parameters["symbols"] = wanted
        query = (
            "SELECT symbol, min(datetime) AS first_day, max(datetime) AS last_day "
            f"FROM {self.qualified_table}{condition} "
            "GROUP BY symbol"
        )
        try:
            frame = self._get_client().query_df(query, parameters=parameters)
        except Exception as exc:  # noqa: BLE001 - 覆盖查询失败退化为随机候选
            logger.warning("分钟缓存覆盖查询失败：{}", exc)
            return {}
        if frame is None or frame.empty:
            return {}
        return {
            str(row["symbol"]): (
                cast(pd.Timestamp, pd.Timestamp(row["first_day"])).date(),
                cast(pd.Timestamp, pd.Timestamp(row["last_day"])).date(),
            )
            for row in frame.to_dict(orient="records")
        }

    def available(self) -> bool:
        try:
            self._get_client().command("SELECT 1")
        except Exception:
            return False
        return True

    def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            self._client.close()
        self._client = None
        self._schema_ready = False


class RedisMinuteCache:
    """可选 Redis 读缓存；Redis 异常时透明降级为直读底层。"""

    name = "redis+minute"

    def __init__(
        self,
        store: MinuteStore,
        url: str,
        *,
        ttl: int = 300,
        namespace: str = "quant:minute",
        client: Any | None = None,
    ) -> None:
        self.store = store
        self.url = url
        self.ttl = max(1, int(ttl))
        self.namespace = namespace
        self._client = client
        self._connect_failed = False

    def _get_client(self) -> Any | None:
        if self._client is not None:
            return self._client
        if self._connect_failed:
            return None
        try:
            import redis
        except ImportError:  # pragma: no cover - 环境相关
            self._connect_failed = True
            return None
        try:
            self._client = redis.Redis.from_url(self.url, decode_responses=False)
        except Exception as exc:  # pragma: no cover - 连接相关
            logger.warning("Redis 初始化失败，分钟线缓存降级直读：{}", exc)
            self._connect_failed = True
            return None
        return self._client

    def _version(self) -> str:
        client = self._get_client()
        if client is None:
            return "0"
        try:
            value = client.get(f"{self.namespace}:version")
        except Exception:
            return "0"
        if value is None:
            return "0"
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="ignore")
        return str(value)

    def _cache_key(
        self,
        symbols: list[str] | None,
        lower: pd.Timestamp | None,
        upper: pd.Timestamp | None,
    ) -> str:
        payload = json.dumps(
            {
                "symbols": symbols,
                "start": lower.isoformat() if lower is not None else None,
                "end": upper.isoformat() if upper is not None else None,
            },
            sort_keys=True,
        )
        digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
        return f"{self.namespace}:{self._version()}:{digest}"

    def read(
        self,
        symbols: Sequence[str] | str | None = None,
        start: date | datetime | str | None = None,
        end: date | datetime | str | None = None,
    ) -> pd.DataFrame:
        lower, upper = normalize_range(start, end)
        wanted = normalize_symbols(symbols)
        client = self._get_client()
        key = self._cache_key(wanted, lower, upper)
        if client is not None:
            try:
                cached = client.get(key)
            except Exception:
                cached = None
            if cached:
                try:
                    return pd.read_parquet(io.BytesIO(cached))
                except Exception:
                    logger.warning("Redis 分钟线缓存损坏，回源读取：{}", key)
        frame = self.store.read(symbols, start, end)
        if client is not None and not frame.empty:
            buffer = io.BytesIO()
            frame.to_parquet(buffer, index=False)
            try:
                client.setex(key, self.ttl, buffer.getvalue())
            except Exception:
                logger.warning("Redis 分钟线缓存写入失败：{}", key)
        return frame

    def coverage(self, symbols: Sequence[str] | str | None) -> dict[str, tuple[date, date]]:
        provider = getattr(self.store, "coverage", None)
        return provider(symbols) if provider is not None else {}

    def write(self, frame: pd.DataFrame) -> int:
        written = self.store.write(frame)
        if written:
            client = self._get_client()
            if client is not None:
                try:
                    client.incr(f"{self.namespace}:version")
                except Exception:
                    logger.warning("Redis 分钟线缓存版本号更新失败")
        return written

    def available(self) -> bool:
        return self.store.available()

    def close(self) -> None:
        self.store.close()
        if self._client is not None and hasattr(self._client, "close"):
            with suppress(Exception):
                self._client.close()
        self._client = None


def create_minute_store(
    settings: Any,
    *,
    data_dir: Path | str | None = None,
    clickhouse_client: Any | None = None,
    redis_client: Any | None = None,
    use_cache: bool = True,
) -> MinuteStore:
    """按配置选择 ClickHouse，探测失败回退 Parquet；可选 Redis 读缓存。"""
    resolved_dir = Path(data_dir or getattr(settings, "data_dir", "data"))
    store: MinuteStore = ParquetMinuteStore(resolved_dir)
    host = getattr(settings, "clickhouse_host", None)
    if host:
        clickhouse = ClickHouseMinuteStore(
            host=host,
            port=int(getattr(settings, "clickhouse_port", 8123)),
            database=str(getattr(settings, "clickhouse_database", "quant")),
            user=str(getattr(settings, "clickhouse_user", "default")),
            password=str(getattr(settings, "clickhouse_password", "") or ""),
            table=str(getattr(settings, "clickhouse_minute_table", "minute_bar")),
            client=clickhouse_client,
            secure=bool(getattr(settings, "clickhouse_secure", False)),
        )
        if clickhouse.available():
            store = clickhouse
        else:
            logger.warning("ClickHouse 不可用（{}:{}），分钟线回退 Parquet", host, clickhouse.port)
    redis_url = getattr(settings, "redis_url", None)
    if use_cache and redis_url:
        store = RedisMinuteCache(
            store,
            str(redis_url),
            ttl=int(getattr(settings, "minute_cache_ttl", 300)),
            client=redis_client,
        )
    return store


__all__ = [
    "MINUTE_COLUMNS",
    "ClickHouseMinuteStore",
    "MinuteStore",
    "MinuteStoreError",
    "MinuteStoreUnavailable",
    "ParquetMinuteStore",
    "RedisMinuteCache",
    "create_minute_store",
    "empty_minute_frame",
    "normalize_minute_frame",
    "normalize_range",
    "normalize_symbols",
]
