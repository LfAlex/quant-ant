"""沪深300 成分月度快照与基准指数日线。

布局（详细设计 §5.5）：
- data/snapshots/csi300_members_{YYYY-MM-DD}.parquet  月度成分快照
- data/snapshots/index_daily_{index_code}.parquet     基准指数日线

来源与日期标注：数据列（source / snap_date / fetched_at）+ Parquet 文件元数据。
历史月度快照主源 baostock query_hs300_stocks(date)，最新一期补源中证官网
（AkShare index_stock_cons_weight_csindex，仅返回最新一期）。
"""

from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path
from typing import Any, cast

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from quant.core.logger import logger
from quant.data.ingestion.akshare_adapter import AkShareAdapter, to_symbol
from quant.data.ingestion.baostock_adapter import BaostockAdapter, _from_baostock_symbol

CSI300 = "000300.SH"
CSI300_CODE = "000300"

# 大盘面板展示的指数；BENCHMARK 用于回测基准锚点。两者都要每日刷新日线。
MARKET_INDEX_CODES = ("000001.SH", "399001.SZ", "000688.SH", "399006.SZ", "899050.BJ")
BENCHMARK_INDEX_CODES = (CSI300,)
INDEX_REFRESH_CODES = MARKET_INDEX_CODES + BENCHMARK_INDEX_CODES

MEMBER_COLUMNS = [
    "index_code",
    "snap_date",
    "symbol",
    "name",
    "weight",
    "source",
    "fetched_at",
]
INDEX_DAILY_COLUMNS = [
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "source",
    "fetched_at",
]

_CODE_ALIASES = ("symbol", "code", "证券代码", "成分券代码", "品种代码")
_NAME_ALIASES = ("name", "code_name", "证券简称", "成分券名称", "品种名称")
_WEIGHT_ALIASES = ("weight", "权重")
_DATE_ALIASES = ("snap_date", "date", "日期", "updateDate")


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):  # 含 pandas.Timestamp
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise TypeError(f"不支持的日期类型: {type(value)!r}")


def _normalize_symbol(value: object) -> str:
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    if not text:
        raise ValueError("成分股代码为空")
    if "." in text:
        left, right = text.split(".", 1)
        if left.lower() in {"sh", "sz", "bj"}:
            return f"{right.zfill(6)}.{left.upper()}"
        if right.upper() in {"SH", "SZ", "BJ"}:
            return f"{left.zfill(6)}.{right.upper()}"
        if left.isdigit():
            return _from_baostock_symbol(text)
    if text.isdigit():
        return to_symbol(text.zfill(6))
    return to_symbol(text)


def _first_column(df: pd.DataFrame, aliases: tuple[str, ...]) -> str | None:
    for alias in aliases:
        if alias in df.columns:
            return alias
    return None


def _index_stem(index_code: str) -> str:
    if index_code == CSI300:
        return "csi300"
    return index_code.replace(".", "_")


def snapshot_path(data_dir: Path, snap_date: date | datetime, index_code: str = CSI300) -> Path:
    day = _as_date(snap_date)
    return (
        Path(data_dir)
        / "snapshots"
        / f"{_index_stem(index_code)}_members_{day.isoformat()}.parquet"
    )


def index_daily_path(data_dir: Path, index_code: str = CSI300) -> Path:
    return Path(data_dir) / "snapshots" / f"index_daily_{index_code}.parquet"


def normalize_member_snapshot(
    raw: pd.DataFrame,
    *,
    index_code: str = CSI300,
    snap_date: date | datetime | None = None,
    source: str,
    fetched_at: datetime | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """原始成分数据 → 规范快照（symbol/snap_date/source 三要素齐全）。"""
    if raw is None or raw.empty:
        raise ValueError("成分快照为空")

    code_col = _first_column(raw, _CODE_ALIASES)
    if code_col is None:
        raise ValueError(f"成分快照缺少代码列（支持 {list(_CODE_ALIASES)}）")

    if snap_date is None:
        date_col = _first_column(raw, _DATE_ALIASES)
        if date_col is None:
            raise ValueError("成分快照缺少日期列，且未显式传入 snap_date")
        dates = pd.to_datetime(raw[date_col], errors="coerce").dropna().unique()
        if len(dates) != 1:
            raise ValueError(f"单个快照只能包含一个日期，实际 {len(dates)} 个")
        day = _as_date(dates[0])
    else:
        day = _as_date(snap_date)

    if not source:
        raise ValueError("成分快照必须标注来源 source")

    name_col = _first_column(raw, _NAME_ALIASES)
    weight_col = _first_column(raw, _WEIGHT_ALIASES)

    if fetched_at is None and "fetched_at" in raw.columns:
        values = raw["fetched_at"].dropna().unique()
        fetched_at = values[0] if len(values) == 1 else None
    stamp = (
        pd.Timestamp(fetched_at) if fetched_at is not None else pd.Timestamp.now(tz="Asia/Shanghai")
    )

    out = pd.DataFrame(
        {
            "index_code": index_code,
            "snap_date": day,
            "symbol": [_normalize_symbol(v) for v in raw[code_col]],
            "name": raw[name_col].astype("string") if name_col else pd.NA,
            "weight": (
                pd.to_numeric(raw[weight_col], errors="coerce") if weight_col else float("nan")
            ),
            "source": source,
            "fetched_at": stamp,
        }
    )
    out = (
        out.drop_duplicates(subset="symbol", keep="last")
        .sort_values("symbol")
        .reset_index(drop=True)
    )
    return cast(pd.DataFrame, out[MEMBER_COLUMNS])


def store_member_snapshot(
    data_dir: Path,
    members: pd.DataFrame,
    *,
    index_code: str = CSI300,
    snap_date: date | datetime | None = None,
    source: str | None = None,
    fetched_at: datetime | pd.Timestamp | None = None,
) -> Path:
    """写入月度快照（幂等覆盖同日文件），返回 Parquet 路径。"""
    if source is None and "source" in members.columns:
        sources = members["source"].dropna().unique()
        if len(sources) == 1:
            source = str(sources[0])
    if source is None:
        raise ValueError("成分快照必须标注来源 source")

    normalized = normalize_member_snapshot(
        members,
        index_code=index_code,
        snap_date=snap_date,
        source=source,
        fetched_at=fetched_at,
    )
    day = _as_date(normalized["snap_date"].iloc[0])
    path = snapshot_path(data_dir, day, index_code)
    path.parent.mkdir(parents=True, exist_ok=True)

    table = pa.Table.from_pandas(normalized, preserve_index=False)
    metadata = dict(table.schema.metadata or {})
    metadata.update(
        {
            b"index_code": index_code.encode(),
            b"snap_date": day.isoformat().encode(),
            b"source": source.encode(),
            b"row_count": str(len(normalized)).encode(),
            b"created_at": pd.Timestamp.now(tz="Asia/Shanghai").isoformat().encode(),
        }
    )
    table = table.replace_schema_metadata(metadata)
    tmp = path.with_name(path.name + ".tmp")
    pq.write_table(table, tmp)
    os.replace(tmp, path)
    return path


def load_member_snapshot(
    data_dir: Path,
    snap_date: date | datetime,
    index_code: str = CSI300,
) -> pd.DataFrame | None:
    path = snapshot_path(data_dir, snap_date, index_code)
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    df["snap_date"] = pd.to_datetime(df["snap_date"]).dt.date
    df["weight"] = pd.to_numeric(df["weight"], errors="coerce")
    return cast(pd.DataFrame, df[MEMBER_COLUMNS])


def list_member_snapshots(data_dir: Path, index_code: str = CSI300) -> list[date]:
    root = Path(data_dir) / "snapshots"
    if not root.exists():
        return []
    prefix = f"{_index_stem(index_code)}_members_"
    days: list[date] = []
    for path in root.glob(f"{prefix}*.parquet"):
        text = path.stem.removeprefix(prefix)
        try:
            days.append(date.fromisoformat(text))
        except ValueError:
            continue
    return sorted(days)


def load_members(data_dir: Path, index_code: str = CSI300) -> pd.DataFrame:
    """拼接全部月度快照（供锚点回测一次性载入）。"""
    frames = []
    for day in list_member_snapshots(data_dir, index_code):
        snapshot = load_member_snapshot(data_dir, day, index_code)
        if snapshot is not None:
            frames.append(snapshot)
    if not frames:
        return pd.DataFrame(columns=pd.Index(MEMBER_COLUMNS))
    return pd.concat(frames, ignore_index=True)


def load_members_asof(
    data_dir: Path,
    as_of: date | datetime,
    index_code: str = CSI300,
) -> tuple[date, pd.DataFrame] | None:
    """取 snap_date <= as_of 的最近一期（防前视）。"""
    day = _as_date(as_of)
    for snap in reversed(list_member_snapshots(data_dir, index_code)):
        if snap <= day:
            snapshot = load_member_snapshot(data_dir, snap, index_code)
            if snapshot is not None:
                return snap, snapshot
    return None


def fetch_member_snapshot(
    as_of: date | datetime | None = None,
    index_code: str = CSI300,
) -> pd.DataFrame:
    """抓取成分快照：历史日期走 baostock，最新一期走中证官网。"""
    if as_of is not None:
        if index_code != CSI300:
            raise ValueError("baostock 历史成分查询仅支持沪深300")
        day = _as_date(as_of)
        adapter = BaostockAdapter()
        try:
            raw = adapter.fetch_index_members(day)
        finally:
            adapter.logout()
        return normalize_member_snapshot(
            raw, index_code=index_code, snap_date=day, source="baostock:hs300"
        )

    raw = AkShareAdapter().fetch_index_members(index_code.split(".")[0])
    return normalize_member_snapshot(raw, index_code=index_code, source="akshare:csindex")


def ingest_member_snapshot(
    data_dir: Path,
    as_of: date | datetime | None = None,
    index_code: str = CSI300,
) -> Path:
    snapshot = fetch_member_snapshot(as_of, index_code)
    return store_member_snapshot(data_dir, snapshot, index_code=index_code)


def normalize_index_daily(raw: pd.DataFrame, *, source: str) -> pd.DataFrame:
    """原始指数日线 → 规范列（trade_date/close/source 必备）。"""
    if raw is None or raw.empty:
        raise ValueError("指数日线为空")
    df = raw.rename(
        columns={
            "date": "trade_date",
            "日期": "trade_date",
            "开盘": "open",
            "最高": "high",
            "最低": "low",
            "收盘": "close",
            "成交量": "volume",
            "成交额": "amount",
        }
    )
    if "trade_date" not in df.columns or "close" not in df.columns:
        raise ValueError("指数日线缺少 trade_date/close 列")
    if not source:
        raise ValueError("指数日线必须标注来源 source")

    def _numeric(col: str) -> pd.Series | float:
        if col in df.columns:
            return cast(pd.Series, pd.to_numeric(df[col], errors="coerce"))
        return float("nan")

    out = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(df["trade_date"]).dt.date,
            "open": _numeric("open"),
            "high": _numeric("high"),
            "low": _numeric("low"),
            "close": pd.to_numeric(df["close"], errors="coerce"),
            "volume": _numeric("volume"),
            "amount": _numeric("amount"),
            "source": source,
            "fetched_at": pd.Timestamp.now(tz="Asia/Shanghai"),
        }
    )
    out = out.dropna(subset="close").sort_values("trade_date").reset_index(drop=True)
    return cast(pd.DataFrame, out[INDEX_DAILY_COLUMNS])


def _write_index_daily(
    data_dir: Path,
    index_code: str,
    normalized: pd.DataFrame,
    *,
    source: str,
) -> Path:
    """把已规范化的日线整体落盘（不加合并逻辑）。"""
    path = index_daily_path(data_dir, index_code)
    path.parent.mkdir(parents=True, exist_ok=True)

    table = pa.Table.from_pandas(normalized, preserve_index=False)
    metadata = dict(table.schema.metadata or {})
    metadata.update(
        {
            b"index_code": index_code.encode(),
            b"source": source.encode(),
            b"row_count": str(len(normalized)).encode(),
            b"created_at": pd.Timestamp.now(tz="Asia/Shanghai").isoformat().encode(),
        }
    )
    table = table.replace_schema_metadata(metadata)
    tmp = path.with_name(path.name + ".tmp")
    pq.write_table(table, tmp)
    os.replace(tmp, path)
    return path


def _resolve_source(daily: pd.DataFrame, source: str | None) -> str:
    if source is None and "source" in daily.columns:
        sources = daily["source"].dropna().unique()
        if len(sources) == 1:
            source = str(sources[0])
    if source is None:
        raise ValueError("指数日线必须标注来源 source")
    return source


def store_index_daily(
    data_dir: Path,
    index_code: str,
    daily: pd.DataFrame,
    *,
    source: str | None = None,
) -> Path:
    """整体覆盖写入：传入什么区间就只剩什么区间。增量刷新请用 append_index_daily。"""
    source = _resolve_source(daily, source)
    normalized = normalize_index_daily(daily, source=source)
    return _write_index_daily(data_dir, index_code, normalized, source=source)


def append_index_daily(
    data_dir: Path,
    index_code: str,
    daily: pd.DataFrame,
    *,
    source: str | None = None,
) -> tuple[Path, int]:
    """增量合并指数日线：保留已有历史，只用新数据覆盖重叠交易日。

    每日任务只拉最近几十天，若走 store_index_daily 会把 2007 年以来的历史
    截断成窗口长度，因此增量刷新必须走这里。
    """
    source = _resolve_source(daily, source)
    fresh = normalize_index_daily(daily, source=source)
    existing = load_index_daily(data_dir, index_code)
    if existing is None or existing.empty:
        merged = fresh
        meta_source = source
    else:
        # 重叠日期以新数据为准，但新数据缺失的字段用旧值补：
        # 新浪源没有成交额，直接 keep=last 会把已有 amount 覆盖成空。
        fresh_idx = fresh.set_index("trade_date")
        old_idx = existing.set_index("trade_date")
        patched = fresh_idx.combine_first(old_idx.reindex(fresh_idx.index))
        merged = pd.concat([old_idx.drop(index=fresh_idx.index, errors="ignore"), patched])
        merged = merged.sort_index().reset_index()
        sources = {str(item) for item in merged["source"].dropna().unique()}
        meta_source = source if sources == {source} else "mixed"
    path = _write_index_daily(data_dir, index_code, merged, source=meta_source)
    return path, len(merged)


def load_index_daily(data_dir: Path, index_code: str = CSI300) -> pd.DataFrame | None:
    path = index_daily_path(data_dir, index_code)
    if not path.exists():
        return None
    df = pd.read_parquet(path)
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.date
    return df.sort_values("trade_date").reset_index(drop=True)


def fetch_index_daily(
    index_code: str,
    start: date | datetime,
    end: date | datetime,
) -> pd.DataFrame:
    """指数日线：东财 → 新浪 → baostock 三级兜底。

    东财偶发被代理或限流掐断，科创50/北证50 在 baostock 没有对应代码，
    因此新浪这一层不能省，否则这两类指数会整体缺失。
    """
    start_day = _as_date(start)
    end_day = _as_date(end)
    errors: list[str] = []
    adapter = AkShareAdapter()
    for source, fetch in (
        ("akshare:eastmoney", adapter.fetch_index_daily),
        ("akshare:sina", adapter.fetch_index_daily_sina),
    ):
        try:
            raw = fetch(index_code, start_day, end_day)
            if raw.empty:
                raise ValueError("返回为空")
            return normalize_index_daily(raw, source=source)
        except Exception as exc:  # noqa: BLE001 - 逐级降级，全部失败才报错
            errors.append(f"{source}: {type(exc).__name__}: {exc}")
            logger.warning(
                "{} 指数日线 {} 失败（{}），继续降级", index_code, source, type(exc).__name__
            )

    bs = BaostockAdapter()
    try:
        raw = bs.fetch_index_daily(index_code, start_day, end_day)
    finally:
        bs.logout()
    if raw.empty:
        raise ValueError(f"{index_code} 指数日线全部来源失败：{'；'.join(errors)}")
    return normalize_index_daily(raw, source="baostock:index")


def ingest_index_daily(
    data_dir: Path,
    index_code: str,
    start: date | datetime,
    end: date | datetime,
) -> Path:
    daily = fetch_index_daily(index_code, start, end)
    return store_index_daily(data_dir, index_code, daily)
