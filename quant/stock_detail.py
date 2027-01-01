"""个股行情页：历史日线、分钟线、技术指标、资金流与财报查询。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import numpy as np
import pandas as pd
from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.core.config import get_settings
from quant.core.logger import logger
from quant.core.numeric import numeric_series
from quant.data.adjust import AdjustmentEngine, CorporateEvent
from quant.data.events import load_events
from quant.data.index_members import MARKET_INDEX_CODES, load_index_daily
from quant.data.indicator_store import IndicatorStore, create_indicator_store
from quant.data.industry import get_industry_at, load_board_snapshot
from quant.data.ingestion.akshare_adapter import COMPANY_PROFILE_FIELDS, AkShareAdapter
from quant.data.minute_store import (
    MinuteStore,
    ParquetMinuteStore,
    create_minute_store,
    empty_minute_frame,
    normalize_minute_frame,
    normalize_range,
)
from quant.data.minutes import (
    AGGREGATE_PERIODS,
    aggregate_minute_bars,
    fetch_history_minutes,
    fetch_minute_bars,
    infer_minute_period,
)
from quant.data.store import read_daily
from quant.factor.indicators import (
    ALGORITHM_VERSION,
    MA_WINDOWS,
    add_technical_indicators,
    normalize_ma_windows,
)

Period = Literal["day", "week", "month", "year"]
MinutePeriod = Literal["1", "5", "10", "15", "30", "60"]
Adjust = Literal["qfq", "hfq", "raw"]
INDICATOR_COLUMNS = (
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
)
_MARKET_INDEX_SYMBOLS = frozenset(MARKET_INDEX_CODES)
_MARKET_INDEX_NAMES = {
    "000001.SH": "上证指数",
    "399001.SZ": "深证成指",
    "000688.SH": "科创50",
    "399006.SZ": "创业板指",
    "899050.BJ": "北证50",
    "000300.SH": "沪深300",
}


def indicator_source_hash(raw: pd.DataFrame, events: list[CorporateEvent]) -> str:
    """原始行情或公司行为变化时使缓存失效。"""
    payload = {
        "daily": _normalize_daily(raw).to_dict(orient="records"),
        "events": [asdict(event) for event in sorted(events, key=lambda item: item.ex_date)],
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class StockNotFoundError(ValueError):
    """股票基础资料不存在。"""


def _number(value: Any) -> float | None:
    if value is None or pd.isna(value):
        return None
    return float(value)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _company_response(
    payload: dict[str, Any], source: str | None, fetched_at: datetime
) -> dict[str, Any]:
    return {
        **{field: payload.get(field) for field in COMPANY_PROFILE_FIELDS},
        "source": source,
        "fetched_at": fetched_at.isoformat(),
    }


def _normalize_daily(raw: pd.DataFrame) -> pd.DataFrame:
    frame = raw.copy()
    if frame.empty:
        return frame
    frame["date"] = pd.to_datetime(frame["date"], errors="raise").dt.date
    for column in (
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
    ):
        if column in frame:
            frame[column] = numeric_series(frame[column])
    return frame.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)


def _resample_daily(frame: pd.DataFrame, period: Period) -> pd.DataFrame:
    if period == "day" or frame.empty:
        return frame.copy()
    source = frame.copy()
    source["_datetime"] = pd.to_datetime(source["date"])
    freq = {"week": "W-FRI", "month": "ME", "year": "YE"}.get(period, "ME")
    aggregations: dict[str, str] = {
        "date": "last",
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
        "amount": "sum",
        "turnover_rate": "sum",
        "tradestatus": "last",
        "isST": "last",
    }
    columns = {column: method for column, method in aggregations.items() if column in source}
    result = source.groupby(pd.Grouper(key="_datetime", freq=freq), sort=True).agg(columns)
    return cast(pd.DataFrame, result).dropna(subset=["close"]).reset_index(drop=True)


def _add_indicators(frame: pd.DataFrame, ma_windows: object = None) -> pd.DataFrame:
    return add_technical_indicators(frame, ma_windows=ma_windows)


def build_kline_frame(
    raw: pd.DataFrame,
    symbol: str,
    *,
    events: list[CorporateEvent] | None = None,
    period: Period = "day",
    adjust: Adjust = "qfq",
    indicators: bool = True,
    ma_windows: object = None,
) -> pd.DataFrame:
    """生成未截窗的复权行情，可单独注入已缓存的指标列。"""
    if period not in ("day", "week", "month", "year"):
        raise ValueError(f"不支持的 K 线周期：{period}")
    if adjust not in ("qfq", "hfq", "raw"):
        raise ValueError(f"不支持的复权方式：{adjust}")
    frame = _normalize_daily(raw)
    if frame.empty:
        return frame
    if adjust != "raw":
        engine = AdjustmentEngine(events or [], allow_qfq=True)
        adjusted = (
            engine.calculate_qfq(symbol, frame)
            if adjust == "qfq"
            else engine.calculate_hfq(symbol, frame)
        )
        for column in ("open", "high", "low", "close"):
            frame[column] = adjusted[f"{adjust}_{column}"]
    frame = _resample_daily(frame, period)
    close = frame["close"].astype(float)
    frame["change"] = close.diff()
    frame["pct_change"] = close.pct_change(fill_method=None) * 100
    return _add_indicators(frame, ma_windows) if indicators else frame


def _slice_kline(
    frame: pd.DataFrame,
    *,
    limit: int,
    start: date | str | None,
    end: date | str | None,
) -> pd.DataFrame:
    lower = cast(pd.Timestamp, pd.Timestamp(start)).date() if start is not None else None
    upper = cast(pd.Timestamp, pd.Timestamp(end)).date() if end is not None else None
    if lower is not None and upper is not None and lower > upper:
        raise ValueError("起始日晚于结束日")
    result = frame
    if not result.empty and lower is not None:
        result = cast(pd.DataFrame, result[result["date"] >= lower])
    if not result.empty and upper is not None:
        result = cast(pd.DataFrame, result[result["date"] <= upper])
    return result.tail(limit).reset_index(drop=True)


def _drop_empty_sessions(frame: pd.DataFrame) -> pd.DataFrame:
    """停牌日 volume=0 的 bar 不展示，复牌日直接接上一交易日。

    指标已在完整历史上算好，这里只过滤展示行，不改变指标结果。
    """
    if frame.empty or "volume" not in frame.columns:
        return frame
    volume = numeric_series(frame["volume"]).fillna(0)
    return frame.loc[volume > 0]


def _kline_rows(frame: pd.DataFrame, ma_windows: object = None) -> list[dict[str, Any]]:
    windows = normalize_ma_windows(ma_windows)
    rows: list[dict[str, Any]] = []
    for item in frame.to_dict(orient="records"):
        time_key = "datetime" if "datetime" in item else "date"
        rows.append(
            {
                time_key: item[time_key].isoformat(),
                **{
                    column: _number(item.get(column))
                    for column in (
                        "open",
                        "high",
                        "low",
                        "close",
                        "volume",
                        "amount",
                        "turnover_rate",
                        "pct_change",
                        "change",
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
                    )
                },
                "ma": {str(window): _number(item.get(f"ma{window}")) for window in windows},
            }
        )
    return rows


def build_kline(
    raw: pd.DataFrame,
    symbol: str,
    *,
    events: list[CorporateEvent] | None = None,
    period: Period = "day",
    adjust: Adjust = "qfq",
    limit: int = 250,
    start: date | str | None = None,
    end: date | str | None = None,
    ma_windows: object = None,
) -> list[dict[str, Any]]:
    """计算完整历史指标后，再按日期和数量截取展示区间。"""
    frame = build_kline_frame(
        raw, symbol, events=events, period=period, adjust=adjust, ma_windows=ma_windows
    )
    return _kline_rows(
        _slice_kline(_drop_empty_sessions(frame), limit=limit, start=start, end=end),
        ma_windows,
    )


def build_minute_kline_frame(
    raw: pd.DataFrame,
    *,
    period: MinutePeriod = "1",
    indicators: bool = True,
    ma_windows: object = None,
) -> pd.DataFrame:
    """由原始分钟线生成指定周期的未截窗行情与指标。"""
    if period not in AGGREGATE_PERIODS:
        raise ValueError(f"不支持的分钟 K 线周期：{period}")
    frame = aggregate_minute_bars(raw, period)
    if frame.empty:
        return frame
    close = frame["close"].astype(float)
    frame["change"] = close.diff()
    frame["pct_change"] = close.pct_change(fill_method=None) * 100
    return _add_indicators(frame, ma_windows) if indicators else frame


def _slice_minute_kline(
    frame: pd.DataFrame,
    *,
    limit: int,
    start: date | datetime | str | None,
    end: date | datetime | str | None,
) -> pd.DataFrame:
    lower, upper = normalize_range(start, end)
    result = frame
    if not result.empty and lower is not None:
        result = result[result["datetime"] >= lower]
    if not result.empty and upper is not None:
        result = result[result["datetime"] <= upper]
    return result.tail(limit).reset_index(drop=True)  # type: ignore[return-value,union-attr]


def build_minute_kline(
    raw: pd.DataFrame,
    *,
    period: MinutePeriod = "1",
    limit: int = 250,
    start: date | datetime | str | None = None,
    end: date | datetime | str | None = None,
    ma_windows: object = None,
) -> list[dict[str, Any]]:
    """计算完整分钟历史指标后，再按时间和数量截取展示区间。"""
    frame = build_minute_kline_frame(raw, period=period, ma_windows=ma_windows)
    return _kline_rows(_slice_minute_kline(frame, limit=limit, start=start, end=end), ma_windows)


def aligned_kline_view(bars: list[dict[str, Any]], ma_windows: object = None) -> dict[str, Any]:
    """提供按索引对齐的前端视图，同时保留旧 bars 字段。"""
    windows = normalize_ma_windows(ma_windows)
    return {
        "kline": [
            {
                "time": bar["datetime"] if "datetime" in bar else bar["date"],
                **{
                    key: bar.get(key)
                    for key in ("open", "high", "low", "close", "volume", "amount")
                },
            }
            for bar in bars
        ],
        "indicators": {
            "ma": {
                str(window): [bar.get("ma", {}).get(str(window)) for bar in bars]
                for window in windows
            },
            "macd": {
                key: [bar.get(source) for bar in bars]
                for key, source in (("dif", "dif"), ("dea", "dea"), ("hist", "macd"))
            },
            "kdj": {key: [bar.get(key) for bar in bars] for key in ("k", "d", "j")},
            "rsi": {"value": [bar.get("rsi") for bar in bars]},
            "boll": {
                key: [bar.get(f"boll_{key}") for bar in bars] for key in ("mid", "upper", "lower")
            },
        },
    }


def estimate_chip_distribution(
    raw: pd.DataFrame,
    symbol: str,
    *,
    events: list[CorporateEvent] | None = None,
    window: int = 120,
    bin_count: int = 40,
    half_life: int = 60,
) -> dict[str, Any]:
    """按历史量价和时间衰减估算筹码，不代表交易所真实持仓分布。"""
    frame = _normalize_daily(raw)
    if frame.empty:
        return {"as_of": None, "points": [], "average_cost": None, "profit_ratio_pct": None}
    adjusted = AdjustmentEngine(events or [], allow_qfq=True).calculate_qfq(symbol, frame)
    for column in ("open", "high", "low", "close"):
        frame[column] = adjusted[f"qfq_{column}"]
    frame = frame.dropna(subset=["high", "low", "close"]).tail(window).reset_index(drop=True)
    frame = frame.loc[(frame["low"] > 0) & (frame["high"] >= frame["low"]), :]
    if frame.empty:
        return {"as_of": None, "points": [], "average_cost": None, "profit_ratio_pct": None}

    lower = float(frame["low"].min())
    upper = float(frame["high"].max())
    centers = (
        np.array([(lower + upper) / 2]) if upper == lower else np.linspace(lower, upper, bin_count)
    )
    weights = np.zeros(len(centers), dtype=float)
    rows = frame[["volume", "high", "low", "close"]].itertuples(index=False, name=None)
    for index, (raw_volume, high, low, close) in enumerate(rows):
        volume = float(raw_volume) if not pd.isna(raw_volume) else 0.0
        if volume <= 0:
            continue
        typical = (float(high) + float(low) + float(close)) / 3
        day_weights = np.zeros(len(centers), dtype=float)
        mask = (centers >= float(low)) & (centers <= float(high))
        if mask.any():
            radius = max((float(high) - float(low)) / 2, 1e-9)
            day_weights[mask] = np.maximum(1 - np.abs(centers[mask] - typical) / radius, 0.05)
        else:
            day_weights[int(np.argmin(np.abs(centers - typical)))] = 1.0
        day_weights /= day_weights.sum()
        decay = 0.5 ** ((len(frame) - 1 - index) / half_life)
        weights += volume * decay * day_weights

    total = float(weights.sum())
    if total <= 0:
        return {
            "as_of": frame["date"].iloc[-1].isoformat(),
            "points": [],
            "average_cost": None,
            "profit_ratio_pct": None,
        }
    latest_close = float(frame["close"].iloc[-1])
    return {
        "as_of": frame["date"].iloc[-1].isoformat(),
        "latest_close": latest_close,
        "average_cost": float(np.dot(centers, weights) / total),
        "profit_ratio_pct": float(weights[centers <= latest_close].sum() / total * 100),
        "points": [
            {"price": round(float(price), 4), "weight_pct": float(weight / total * 100)}
            for price, weight in zip(centers, weights, strict=True)
        ],
    }


class StockDetailService:
    def __init__(
        self,
        conn: Connection,
        data_dir: Path | str,
        *,
        minute_store: MinuteStore | None = None,
        indicator_store: IndicatorStore | None = None,
        history_minutes: Callable[[str, date], pd.DataFrame] | None = None,
    ) -> None:
        self.conn = conn
        self.data_dir = Path(data_dir)
        self.minute_store = minute_store
        self.indicator_store = indicator_store
        self.history_minutes = history_minutes

    def _profile(self, symbol: str) -> dict[str, Any]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT symbol, name, exchange, board, list_date, list_lunar, bazi "
                "FROM stock WHERE symbol = %s",
                (symbol,),
            )
            row = cur.fetchone()
        if row is None:
            raise StockNotFoundError(f"股票 {symbol} 不存在")
        bazi = row[6]
        if isinstance(bazi, str):
            bazi = json.loads(bazi) if bazi else None
        return {
            "symbol": row[0],
            "name": row[1],
            "exchange": row[2],
            "board": row[3],
            "list_date": row[4].isoformat() if row[4] else None,
            "list_lunar": row[5],
            "bazi": bazi,
        }

    def _raw_daily(self, symbol: str) -> pd.DataFrame:
        if symbol in _MARKET_INDEX_SYMBOLS:
            frame = load_index_daily(self.data_dir, symbol)
            if frame is not None:
                frame = frame.rename(columns={"trade_date": "date"})
        else:
            frame = read_daily(self.data_dir, symbol)
        return _normalize_daily(frame) if frame is not None else pd.DataFrame()

    def _events(self, symbol: str) -> list[CorporateEvent]:
        return load_events(self.conn, symbol)

    def _read_minutes(self, symbol: str) -> tuple[pd.DataFrame, str]:
        """分时与分钟 K 线共用读取，并在本地为空或落后日线时懒补 1m。"""
        store = self.minute_store or create_minute_store(get_settings(), data_dir=self.data_dir)
        owns_store = self.minute_store is None
        source = store.name
        try:
            frame = store.read(symbol)
            if frame.empty and self.minute_store is None:
                parquet = ParquetMinuteStore(self.data_dir)
                fallback = parquet.read(symbol)
                if not fallback.empty:
                    frame = fallback
                    source = parquet.name

            daily = self._raw_daily(symbol)
            stale = frame.empty or (
                not daily.empty and frame["datetime"].max().date() < daily["date"].max()
            )
            if stale:
                cached = frame.copy()
                try:
                    # 按存量粒度补数：已有 5 分钟数据时补 1 分钟会污染聚合口径
                    fetched = fetch_minute_bars(symbol, infer_minute_period(cached))
                    if fetched.empty:
                        raise RuntimeError("补数接口返回空数据")
                    store.write(fetched)
                    refreshed = store.read(symbol)
                    refreshed_source = store.name
                    if refreshed.empty and self.minute_store is None:
                        parquet = ParquetMinuteStore(self.data_dir)
                        fallback = parquet.read(symbol)
                        if not fallback.empty:
                            refreshed = fallback
                            refreshed_source = parquet.name
                    if refreshed.empty:
                        raise RuntimeError("补数写入后读取仍为空")
                    frame = refreshed
                    source = refreshed_source
                except Exception as exc:  # noqa: BLE001 - 有缓存时必须保留可用行情
                    if cached.empty:
                        raise RuntimeError(
                            f"股票 {symbol} 无本地分钟缓存，分钟补数失败：{exc}"
                        ) from exc
                    logger.warning("股票 {} 分钟补数失败，保留本地缓存：{}", symbol, exc)
                    frame = cached
            return frame, source
        finally:
            if owns_store:
                store.close()

    def overview(self, symbol: str) -> dict[str, Any]:
        symbol = symbol.upper()
        if symbol in _MARKET_INDEX_SYMBOLS:
            profile = {
                "symbol": symbol,
                "name": _MARKET_INDEX_NAMES.get(symbol, symbol),
                "exchange": symbol.split(".")[-1],
                "board": "指数",
                "list_date": None,
            }
        else:
            profile = self._profile(symbol)
        daily = self._raw_daily(symbol)
        quote = None
        previous_close = None
        if not daily.empty:
            latest = daily.iloc[-1]
            if len(daily) > 1:
                previous_close = _number(daily.iloc[-2]["close"])
            quote = {
                column: _number(latest.get(column))
                for column in (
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
                )
            }
            quote["trade_date"] = latest["date"].isoformat()
            quote["previous_close"] = previous_close
        return {
            "profile": profile,
            "quote": quote,
            "data_mode": "historical",
            "volume_unit": "手",
        }

    def kline(
        self,
        symbol: str,
        period: Period,
        adjust: Adjust,
        limit: int,
        *,
        start: date | None = None,
        end: date | None = None,
        ma_windows: object = None,
    ) -> dict[str, Any]:
        symbol = symbol.upper()
        if symbol not in _MARKET_INDEX_SYMBOLS:
            self._profile(symbol)
        raw = self._raw_daily(symbol)
        events = (
            self._events(symbol)
            if symbol not in _MARKET_INDEX_SYMBOLS and adjust != "raw" and not raw.empty
            else []
        )
        windows = normalize_ma_windows(ma_windows)
        # 指标缓存只存默认均线列，自定义周期直接走 Python 计算。
        cacheable = period == "day" and windows == MA_WINDOWS
        store = self.indicator_store if cacheable else None
        owns_store = False
        if cacheable and store is None and not raw.empty:
            store = create_indicator_store(get_settings())
            owns_store = store is not None
        cache_status = "disabled" if not cacheable else "not_configured"
        source = "python"
        try:
            frame = build_kline_frame(
                raw,
                symbol,
                events=events,
                period=period,
                adjust=adjust,
                indicators=store is None,
                ma_windows=windows,
            )
            if store is not None and not frame.empty:
                source_hash = indicator_source_hash(raw, events)
                try:
                    cached = store.read(symbol, adjust, ALGORITHM_VERSION, source_hash)
                except Exception:  # noqa: BLE001 - 缓存故障透明降级 Python
                    cached = None
                    cache_status = "python_fallback"
                cache_hit = (
                    cached is not None
                    and len(cached) == len(frame)
                    and set(INDICATOR_COLUMNS).issubset(cached.columns)
                    and "date" in cached
                    and pd.to_datetime(cached["date"]).dt.date.tolist() == frame["date"].tolist()
                )
                if cached is not None and cache_hit:
                    for column in INDICATOR_COLUMNS:
                        frame[column] = cached[column].to_numpy()
                    cache_status = "hit"
                    source = "clickhouse"
                else:
                    frame = _add_indicators(frame, windows)
                    try:
                        written = store.write(frame, symbol, adjust, ALGORITHM_VERSION, source_hash)
                    except Exception:  # noqa: BLE001 - 写缓存失败不影响行情响应
                        written = 0
                    if cache_status != "python_fallback":
                        cache_status = "written" if written == len(frame) else "python_fallback"
            visible = _drop_empty_sessions(frame)
            bars = _kline_rows(_slice_kline(visible, limit=limit, start=start, end=end), windows)
        finally:
            if owns_store and store is not None:
                store.close()
        return {
            "symbol": symbol,
            "period": period,
            "adjust": adjust,
            "bars": bars,
            **aligned_kline_view(bars, windows),
            "indicator_meta": {
                "algorithm_version": ALGORITHM_VERSION,
                "source": source,
                "cache": cache_status,
            },
            "data_mode": "historical",
            "volume_unit": "手",
        }

    def minute_kline(
        self,
        symbol: str,
        period: MinutePeriod = "1",
        limit: int = 250,
        *,
        start: date | datetime | str | None = None,
        end: date | datetime | str | None = None,
        ma_windows: object = None,
    ) -> dict[str, Any]:
        """分钟原始价 K 线；指标在完整历史上计算，缓存仅用于分钟原始数据。"""
        if period not in AGGREGATE_PERIODS:
            raise ValueError(f"不支持的分钟 K 线周期：{period}")
        symbol = symbol.upper()
        if symbol not in _MARKET_INDEX_SYMBOLS:
            self._profile(symbol)
        windows = normalize_ma_windows(ma_windows)
        raw, _ = self._read_minutes(symbol)
        bars = build_minute_kline(
            raw, period=period, limit=limit, start=start, end=end, ma_windows=windows
        )
        return {
            "symbol": symbol,
            "period": period,
            "adjust": "raw",
            "bars": bars,
            **aligned_kline_view(bars, windows),
            "indicator_meta": {
                "algorithm_version": ALGORITHM_VERSION,
                "source": "python",
                "cache": "disabled",
            },
            "data_mode": "historical",
            "volume_unit": "股",
        }

    def realtime_bars(
        self,
        symbol: str,
        snapshots: list[dict[str, Any]],
        period: Period,
        adjust: Adjust,
        ma_windows: object = None,
    ) -> dict[str, Any]:
        """把连接内已收到的分钟快照合并历史日线，重算最新指标。"""
        symbol = symbol.upper()
        self._profile(symbol)
        minute = pd.DataFrame(snapshots)
        if minute.empty:
            raise ValueError("实时快照不能为空")
        minute["datetime"] = pd.to_datetime(minute["datetime"], errors="raise")
        minute = minute.sort_values("datetime")
        minute["date"] = minute["datetime"].dt.date
        current = cast(
            pd.DataFrame,
            minute.groupby("date", as_index=False).agg(
                open=("open", "first"),
                high=("high", "max"),
                low=("low", "min"),
                close=("close", "last"),
                volume=("volume", "sum"),
                amount=("amount", "sum"),
            ),
        ).sort_values("date")
        current["volume"] = current["volume"] / 100
        raw = self._raw_daily(symbol)
        if not raw.empty:
            raw = cast(pd.DataFrame, raw[~raw["date"].isin(current["date"])])
        merged = pd.concat([raw, current], ignore_index=True)
        bars = build_kline(
            merged,
            symbol,
            events=self._events(symbol) if adjust != "raw" else [],
            period=period,
            adjust=adjust,
            limit=1,
            ma_windows=ma_windows,
        )
        return {"bar": bars[-1], **aligned_kline_view(bars, ma_windows)}

    def intraday(self, symbol: str, day: date | None = None) -> dict[str, Any]:
        """指定交易日（缺省为最近有数据的一天）的分时点；给不出数据时 points 为空。

        本地分钟库只保留滚动窗口，回看更早日期时按日回退 baostock 5 分钟历史；
        该结果不回写本地库，避免 1 分钟与 5 分钟混存破坏周期聚合。
        """
        symbol = symbol.upper()
        is_index = symbol in _MARKET_INDEX_SYMBOLS
        if not is_index:
            self._profile(symbol)
        try:
            frame, source = self._read_minutes(symbol)
        except RuntimeError as exc:
            if day is None:
                raise
            logger.warning("股票 {} 分钟缓存不可用，尝试历史分时回退：{}", symbol, exc)
            frame, source = empty_minute_frame(), "unavailable"
        if frame.empty and day is None:
            return {
                "symbol": symbol,
                "trade_date": None,
                "previous_close": None,
                "points": [],
                "period": None,
                "data_mode": "historical",
                "is_realtime": False,
                "source": source,
                "volume_unit": "股",
            }
        if not frame.empty:
            frame = frame.sort_values("datetime").reset_index(drop=True)
        target_day = day if day is not None else frame["datetime"].iloc[-1].date()
        if not frame.empty:
            frame = cast(pd.DataFrame, frame[frame["datetime"].dt.date == target_day])
        daily = self._raw_daily(symbol)
        earlier = daily[daily["date"] < target_day] if not daily.empty else daily
        previous_close = _number(earlier.iloc[-1]["close"]) if not earlier.empty else None
        if frame.empty and day is not None and not is_index:
            fetcher = self.history_minutes or fetch_history_minutes
            try:
                history = fetcher(symbol, target_day)
            except Exception as exc:  # noqa: BLE001 - 历史源失败按无数据处理
                logger.warning("股票 {} {} 历史分时回退失败：{}", symbol, target_day, exc)
                history = None
            if history is not None and not history.empty:
                frame = normalize_minute_frame(history)
                source = "baostock"
        if frame.empty:
            return {
                "symbol": symbol,
                "trade_date": None,
                "previous_close": previous_close,
                "points": [],
                "period": None,
                "data_mode": "historical",
                "is_realtime": False,
                "source": source,
                "volume_unit": "股",
            }
        # 分钟库不记录周期，按当天相邻 bar 间隔回推是 1 分钟还是 5 分钟。
        period = infer_minute_period(frame)
        points = [
            {
                "datetime": item["datetime"].isoformat(),
                "time": item["datetime"].strftime("%H:%M"),
                "open": _number(item["open"]),
                "high": _number(item["high"]),
                "low": _number(item["low"]),
                "close": _number(item["close"]),
                "volume": _number(item["volume"]),
                "amount": _number(item["amount"]),
            }
            for item in frame.to_dict(orient="records")
        ]
        first = frame.iloc[0]
        minute_labels = frame["datetime"].dt.strftime("%H:%M")
        if first["datetime"].strftime("%H:%M") == "09:31" and "09:30" not in set(minute_labels):
            open_price = _number(first["open"])
            opening = first["datetime"].replace(hour=9, minute=30, second=0, microsecond=0)
            points.insert(
                0,
                {
                    "datetime": opening.isoformat(),
                    "time": "09:30",
                    "open": open_price,
                    "high": open_price,
                    "low": open_price,
                    "close": open_price,
                    "volume": 0.0,
                    "amount": 0.0,
                },
            )
        return {
            "symbol": symbol,
            "trade_date": target_day.isoformat(),
            "previous_close": previous_close,
            "points": points,
            "period": period,
            "data_mode": "historical",
            "is_realtime": False,
            "source": source,
            "volume_unit": "股",
        }

    def chips(self, symbol: str, window: int = 120, end: date | None = None) -> dict[str, Any]:
        symbol = symbol.upper()
        # 指数不在 stock 表、也没有公司行为；日线来自指数快照，筹码同样可按量价估算。
        is_index = symbol in _MARKET_INDEX_SYMBOLS
        if not is_index:
            self._profile(symbol)
        raw = self._raw_daily(symbol)
        if end is not None:
            # 十字光标回看时只使用当日及此前行情，避免筹码估算包含未来数据。
            raw = cast(pd.DataFrame, raw[raw["date"] <= end])
        payload = estimate_chip_distribution(
            raw, symbol, events=[] if is_index else self._events(symbol), window=window
        )
        return {
            "symbol": symbol,
            **payload,
            "estimated": True,
            "adjust": "qfq",
            "window": window,
            "method": f"近 {window} 个交易日量价按价格区间分配，并以 60 日半衰期衰减",
        }

    def fund_flow(self, symbol: str, limit: int = 120) -> dict[str, Any]:
        symbol = symbol.upper()
        self._profile(symbol)
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT trade_date, main_net_amount, source FROM fund_flow "
                "WHERE symbol = %s ORDER BY trade_date DESC LIMIT %s",
                (symbol, limit),
            )
            rows = list(reversed(cur.fetchall()))
        items = [
            {
                "trade_date": row[0].isoformat(),
                "main_net_amount": _number(row[1]),
                "source": row[2],
            }
            for row in rows
        ]
        return {
            "symbol": symbol,
            "items": items,
            "amount_unit": "元",
            "has_order_size_breakdown": False,
        }

    def _sectors(self, symbol: str, profile: dict[str, Any]) -> dict[str, Any]:
        industry = get_industry_at(self.conn, symbol, date.today())
        em_snap_date, em_boards = load_board_snapshot(self.conn, symbol, "industry")
        with self.conn.cursor() as cur:
            cur.execute(
                """
                WITH latest_concept AS (
                    SELECT MAX(snap_date) AS snap_date FROM concept_member
                )
                SELECT latest_concept.snap_date, concept_member.concept_name
                FROM latest_concept
                LEFT JOIN concept_member
                  ON concept_member.snap_date = latest_concept.snap_date
                 AND concept_member.symbol = %s
                ORDER BY concept_member.concept_name
                """,
                (symbol,),
            )
            rows = cur.fetchall()
        return {
            "market_board": profile["board"],
            "sw_industry": (
                {
                    "code": industry.sw_code,
                    "name": industry.sw_name,
                    "parent_name": industry.parent_name,
                    "effective_date": industry.effective_date.isoformat(),
                }
                if industry is not None
                else None
            ),
            "em_industry": (
                {
                    "code": em_boards[0].get("code"),
                    "name": em_boards[0].get("name"),
                    "snap_date": em_snap_date.isoformat() if em_snap_date else None,
                }
                if em_boards
                else None
            ),
            "concept_snap_date": rows[0][0].isoformat() if rows and rows[0][0] else None,
            "concepts": [row[1] for row in rows if row[1] is not None],
        }

    def _read_company_cache(self, symbol: str) -> dict[str, Any] | None:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT payload, source, fetched_at FROM stock_company_profile WHERE symbol = %s",
                (symbol,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        payload = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        return {"payload": payload, "source": row[1], "fetched_at": row[2]}

    def _company(self, symbol: str) -> tuple[dict[str, Any] | None, list[str]]:
        now = _utc_now()
        cached = self._read_company_cache(symbol)
        cached_company = None
        if cached is not None:
            fetched_at = cached["fetched_at"]
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=UTC)
            cached_company = _company_response(cached["payload"], cached["source"], fetched_at)
            if now - fetched_at < timedelta(days=7):
                return cached_company, []

        try:
            fetched = AkShareAdapter().fetch_company_profile(symbol)
        except Exception as exc:  # noqa: BLE001 - 外部公司资料不能影响财报
            warning = f"公司资料刷新失败：{exc}"
            logger.warning("股票 {} {}", symbol, warning)
            return cached_company, [warning]

        warnings = [str(item) for item in fetched.get("warnings", [])]
        if not fetched.get("source"):
            return cached_company, warnings

        merged: dict[str, Any] = dict.fromkeys(COMPANY_PROFILE_FIELDS)
        if cached is not None:
            for field in COMPANY_PROFILE_FIELDS:
                value = cached["payload"].get(field)
                if value is not None:
                    merged[field] = value
        for field in COMPANY_PROFILE_FIELDS:
            value = fetched.get("payload", {}).get(field)
            if value is not None:
                merged[field] = value
        company = _company_response(merged, fetched["source"], now)
        try:
            with self.conn.transaction(), self.conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO stock_company_profile (symbol, payload, source, fetched_at)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (symbol) DO UPDATE SET
                      payload = EXCLUDED.payload,
                      source = EXCLUDED.source,
                      fetched_at = EXCLUDED.fetched_at
                    """,
                    (symbol, Jsonb(merged), fetched["source"], now),
                )
        except Exception as exc:  # noqa: BLE001 - 缓存写失败仍返回新资料和财报
            self.conn.rollback()
            warning = f"公司资料缓存写入失败：{exc}"
            warnings.append(warning)
            logger.warning("股票 {} {}", symbol, warning)
        return company, warnings

    def f10(self, symbol: str, limit: int = 12) -> dict[str, Any]:
        symbol = symbol.upper()
        profile = self._profile(symbol)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (report_period)
                       report_period, announce_date, avail_date, revenue, net_profit,
                       total_assets, total_liab, roe, yoy_profit, is_audited, source
                FROM financial_report
                WHERE symbol = %s
                ORDER BY report_period DESC, announce_date DESC, avail_date DESC
                LIMIT %s
                """,
                (symbol, limit),
            )
            rows = cur.fetchall()
        descending = [
            {
                "report_period": row[0],
                "announce_date": row[1].isoformat() if row[1] else None,
                "avail_date": row[2].isoformat() if row[2] else None,
                "revenue": _number(row[3]),
                "net_profit": _number(row[4]),
                "total_assets": _number(row[5]),
                "total_liab": _number(row[6]),
                "roe": _number(row[7]),
                "yoy_profit": _number(row[8]),
                "is_audited": row[9],
                "source": row[10],
            }
            for row in rows
        ]
        sectors = self._sectors(symbol, profile)
        try:
            company, warnings = self._company(symbol)
        except Exception as exc:  # noqa: BLE001 - 缓存读取异常时保留 F10 其它内容
            self.conn.rollback()
            company = None
            warnings = [f"公司资料缓存读取失败：{exc}"]
            logger.warning("股票 {} 公司资料缓存读取失败：{}", symbol, exc)
        return {
            "profile": profile,
            "latest": descending[0] if descending else None,
            "reports": list(reversed(descending)),
            "ratio_unit": "小数（0.1 = 10%）",
            "sectors": sectors,
            "company": company,
            "warnings": warnings,
        }


__all__ = [
    "StockDetailService",
    "StockNotFoundError",
    "aligned_kline_view",
    "build_kline",
    "build_minute_kline",
    "build_minute_kline_frame",
    "estimate_chip_distribution",
]
