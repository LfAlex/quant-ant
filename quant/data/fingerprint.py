"""数据指纹台账：按交易日记录各数据域内容哈希，供快照引用与修订判定。

日线是 Parquet 覆盖写，没有 append-only 台账；同一 scope 同一日哈希变化即视为
数据被修订。主表按 `(fingerprint_date, scope)` 只保留最新值，历史值写入
`data_fingerprint_revision`，不能靠主表回放旧内容。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, LiteralString, cast

import pandas as pd
import pyarrow.dataset as ds
from pandas.util import hash_pandas_object
from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.core.db import require_row
from quant.core.logger import logger
from quant.data.index_members import MEMBER_COLUMNS
from quant.data.store import DAILY_COLUMNS

PROTOCOL_START = date(2007, 1, 1)
_HASH_VERSION = "sha256-hashsum-v1"
_MASK64 = (1 << 64) - 1


@dataclass(frozen=True)
class _SqlScope:
    scope: str
    table: LiteralString
    date_expr: LiteralString
    exclude: tuple[LiteralString, ...] = ()


_SQL_SCOPES = (
    _SqlScope("daily_valuation", "daily_valuation", "t.trade_date"),
    _SqlScope(
        "financial_report",
        "financial_report",
        "t.avail_date",
        ("id", "balance_fetched_at"),
    ),
    _SqlScope(
        "corporate_event",
        "corporate_event",
        "COALESCE(t.announce_date, t.ex_date)",
        ("id",),
    ),
    _SqlScope("sw_industry", "sw_industry_map", "t.effective_date"),
    _SqlScope("trading_calendar", "trade_calendar", "t.cal_date"),
)

FINGERPRINT_SCOPES = (
    "daily_bars",
    *(spec.scope for spec in _SQL_SCOPES),
    "index_members",
)


@dataclass(frozen=True)
class Fingerprint:
    fingerprint_date: date
    scope: str
    content_hash: str
    row_count: int
    detail: dict[str, Any] = field(default_factory=dict)


class FingerprintGapError(RuntimeError):
    """区间内缺少交易日指纹；调用方不得把缺指纹当成未修订。"""

    def __init__(self, scope: str, start: date, end: date, missing: list[date]) -> None:
        self.scope = scope
        self.start = start
        self.end = end
        self.missing = missing
        preview = "、".join(day.isoformat() for day in missing[:8])
        more = f" 等 {len(missing)} 天" if len(missing) > 8 else ""
        super().__init__(f"{scope} 在 {start}~{end} 缺少指纹：{preview}{more}")


def _normalize_hash_sum(value: int) -> int:
    return int(value) & _MASK64


def _combine(row_count: int, hash_sum: int) -> str:
    payload = f"{_HASH_VERSION}|{int(row_count)}|{_normalize_hash_sum(hash_sum)}"
    return hashlib.sha256(payload.encode()).hexdigest()


def _hash_rows(frame: pd.DataFrame) -> tuple[int, int]:
    if frame.empty:
        return 0, 0
    # pandas.util exposes this function through a dynamic import.
    hash_rows = cast(Callable[[pd.DataFrame, bool], pd.Series], hash_pandas_object)
    hashes = hash_rows(frame, False).to_numpy(dtype="uint64")
    return len(frame), int(hashes.sum(dtype="uint64"))


def _accumulate(parts: dict[date, list[int]], day: date, row_count: int, hash_sum: int) -> None:
    bucket = parts.setdefault(day, [0, 0])
    bucket[0] += row_count
    bucket[1] += hash_sum


def _daily_bar_parts(data_dir: Path, start: date, end: date) -> dict[date, list[int]]:
    root = data_dir / "daily"
    parts: dict[date, list[int]] = {}
    if not root.exists():
        return parts
    for year in range(start.year, end.year + 1):
        year_dir = root / f"year={year}"
        if not year_dir.exists():
            continue
        # 老分区没有 tradestatus/isST；缺列按 NA 计，避免同一内容因列存在与否而漂移。
        dataset = ds.dataset(year_dir, format="parquet")
        columns = [name for name in DAILY_COLUMNS if name in dataset.schema.names]
        date_filter = (ds.field("date") >= start) & (ds.field("date") <= end)
        table = dataset.to_table(columns=columns, filter=date_filter)
        frame = table.to_pandas().reindex(columns=DAILY_COLUMNS)
        if frame.empty:
            continue
        days = pd.to_datetime(frame["date"], errors="coerce")
        valid = days.notna()
        if not valid.all():
            frame = frame.loc[valid].reset_index(drop=True)
            days = cast(pd.Series, days[valid]).reset_index(drop=True)
        if frame.empty:
            continue
        for day, chunk in frame.groupby(days.dt.date, sort=False):
            _accumulate(parts, day, *_hash_rows(chunk))
    return parts


def _index_member_parts(data_dir: Path, start: date, end: date) -> dict[date, list[int]]:
    parts: dict[date, list[int]] = {}
    root = data_dir / "snapshots"
    if not root.exists():
        return parts
    for path in sorted(root.glob("csi300_members_*.parquet")):
        try:
            frame = pd.read_parquet(path)
        except Exception as exc:  # noqa: BLE001 - 单个坏快照不能冒充空内容
            logger.warning("成分快照 {} 读取失败，指纹降级：{}", path.name, exc)
            raise
        if frame.empty:
            continue
        if "snap_date" in frame.columns:
            days = pd.to_datetime(frame["snap_date"], errors="coerce")
        else:
            days = pd.to_datetime(pd.Series([path.stem[-10:]] * len(frame)), errors="coerce")
        valid = days.notna()
        if not valid.any():
            continue
        frame = frame.loc[valid].reset_index(drop=True)
        frame = frame.reindex(columns=MEMBER_COLUMNS)
        day_keys = pd.to_datetime(cast(pd.Series, days[valid]).reset_index(drop=True)).dt.date
        in_range = day_keys.map(lambda day: start <= day <= end)
        if not in_range.any():
            continue
        for day, chunk in frame.loc[in_range].groupby(day_keys[in_range], sort=False):
            _accumulate(parts, day, *_hash_rows(chunk))
    return parts


def _sql_parts(conn: Connection, spec: _SqlScope, start: date, end: date) -> dict[date, list[int]]:
    json_expr = "to_jsonb(t)"
    for column in spec.exclude:
        json_expr += f" - '{column}'"
    sql = (
        f"SELECT {spec.date_expr} AS day, count(*)::bigint, "
        f"COALESCE(sum(hashtextextended(({json_expr})::text, 0)), 0) "
        f"FROM {spec.table} t "
        f"WHERE {spec.date_expr} IS NOT NULL AND {spec.date_expr} BETWEEN %s AND %s "
        f"GROUP BY 1"
    )
    parts: dict[date, list[int]] = {}
    with conn.cursor() as cur:
        cur.execute(sql, (start, end))
        for day, row_count, hash_sum in cur.fetchall():
            if not isinstance(day, date):
                day = cast(pd.Timestamp, pd.Timestamp(day)).date()
            _accumulate(parts, day, int(row_count), int(hash_sum))
    return parts


def _open_days(conn: Connection, start: date, end: date) -> list[date]:
    if start > end:
        return []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT cal_date FROM trade_calendar "
            "WHERE is_open AND cal_date BETWEEN %s AND %s ORDER BY cal_date",
            (start, end),
        )
        return [row[0] for row in cur.fetchall()]


def _scope_has_rows(conn: Connection, scope: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM data_fingerprint WHERE scope = %s LIMIT 1", (scope,))
        return cur.fetchone() is not None


def _existing(
    conn: Connection, scope: str, start: date, end: date
) -> dict[date, tuple[str, int, dict[str, Any]]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT fingerprint_date, content_hash, row_count, detail "
            "FROM data_fingerprint WHERE scope = %s AND fingerprint_date BETWEEN %s AND %s",
            (scope, start, end),
        )
        return {
            row[0]: (str(row[1]), int(row[2] or 0), dict(row[3] or {})) for row in cur.fetchall()
        }


def _write(
    conn: Connection,
    records: list[Fingerprint],
    revisions: list[dict[str, Any]],
) -> None:
    if not records:
        return
    revision_rows = [
        (
            item["fingerprint_date"],
            item["scope"],
            item["old_hash"],
            item["old_row_count"],
            item["new_hash"],
            item["new_row_count"],
            item["new_row_count"] - item["old_row_count"],
            Jsonb(item["detail"]),
        )
        for item in revisions
    ]
    with conn.cursor() as cur:
        if revision_rows:
            cur.executemany(
                """
                INSERT INTO data_fingerprint_revision
                  (fingerprint_date, scope, old_hash, old_row_count, new_hash,
                   new_row_count, row_delta, detail)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                revision_rows,
            )
        cur.executemany(
            """
            INSERT INTO data_fingerprint
              (fingerprint_date, scope, content_hash, row_count, detail)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (fingerprint_date, scope) DO UPDATE SET
              content_hash = EXCLUDED.content_hash,
              row_count = EXCLUDED.row_count,
              detail = EXCLUDED.detail,
              created_at = now()
            """,
            [
                (
                    item.fingerprint_date,
                    item.scope,
                    item.content_hash,
                    item.row_count,
                    Jsonb(item.detail),
                )
                for item in records
            ],
        )
    conn.commit()


def update_fingerprints(
    conn: Connection,
    data_dir: Path,
    start: date,
    end: date,
    *,
    scopes: Iterable[str] | None = None,
    protocol_start: date = PROTOCOL_START,
    today: date | None = None,
) -> dict[str, Any]:
    """计算并写入窗口内各 scope 指纹；scope 首次出现时回填到协议起点。"""
    selected = tuple(scopes or FINGERPRINT_SCOPES)
    unknown = [scope for scope in selected if scope not in FINGERPRINT_SCOPES]
    if unknown:
        raise ValueError(f"未知数据域：{', '.join(unknown)}")
    if start > end:
        raise ValueError("start 不能晚于 end")
    cutoff = min(end, today or date.today())
    if start > cutoff:
        return {"status": "ok", "days": 0, "written": 0, "revisions": []}

    window_days = _open_days(conn, start, cutoff)
    day_cache: dict[tuple[date, date], list[date]] = {(start, cutoff): window_days}
    records: list[Fingerprint] = []
    revisions: list[dict[str, Any]] = []

    sql_specs = {spec.scope: spec for spec in _SQL_SCOPES}
    for scope in selected:
        baseline = not _scope_has_rows(conn, scope)
        span_start = min(protocol_start, start) if baseline else start
        span_end = cutoff if baseline else cutoff
        key = (span_start, span_end)
        if key not in day_cache:
            day_cache[key] = _open_days(conn, span_start, span_end)
        days = day_cache[key]

        if scope == "daily_bars":
            parts = _daily_bar_parts(data_dir, span_start, span_end)
        elif scope == "index_members":
            parts = _index_member_parts(data_dir, span_start, span_end)
        else:
            parts = _sql_parts(conn, sql_specs[scope], span_start, span_end)

        old = _existing(conn, scope, span_start, span_end)
        for day in days:
            row_count, hash_sum = parts.get(day, (0, 0))
            content_hash = _combine(row_count, hash_sum)
            detail = {
                "algorithm": _HASH_VERSION,
                "row_hash_sum": str(_normalize_hash_sum(hash_sum)),
            }
            if day in old:
                old_hash, old_rows, old_detail = old[day]
                if old_hash != content_hash:
                    revisions.append(
                        {
                            "fingerprint_date": day,
                            "scope": scope,
                            "old_hash": old_hash,
                            "old_row_count": old_rows,
                            "new_hash": content_hash,
                            "new_row_count": row_count,
                            "detail": {
                                "row_delta": row_count - old_rows,
                                "old_detail": old_detail,
                                "new_detail": detail,
                            },
                        }
                    )
            records.append(Fingerprint(day, scope, content_hash, row_count, detail))

    _write(conn, records, revisions)
    if revisions:
        logger.warning(
            "数据指纹发现 {} 处修订：{}",
            len(revisions),
            "、".join(f"{item['scope']}@{item['fingerprint_date']}" for item in revisions[:8]),
        )
    return {
        "status": "ok",
        "days": len(window_days),
        "written": len(records),
        "revisions": revisions,
    }


def fingerprint_range(
    conn: Connection,
    scope: str,
    start: date,
    end: date,
) -> list[dict[str, Any]]:
    """返回区间内每个交易日的指纹；缺任一交易日即报错，不静默跳过。"""
    if scope not in FINGERPRINT_SCOPES:
        raise ValueError(f"未知数据域：{scope}")
    if start > end:
        raise ValueError("start 不能晚于 end")
    days = _open_days(conn, start, end)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT fingerprint_date, content_hash, row_count, detail "
            "FROM data_fingerprint WHERE scope = %s AND fingerprint_date BETWEEN %s AND %s "
            "ORDER BY fingerprint_date",
            (scope, start, end),
        )
        rows = {
            row[0]: {
                "fingerprint_date": row[0],
                "scope": scope,
                "content_hash": str(row[1]),
                "row_count": int(row[2] or 0),
                "detail": dict(row[3] or {}),
            }
            for row in cur.fetchall()
        }
    missing = [day for day in days if day not in rows]
    if missing:
        raise FingerprintGapError(scope, start, end, missing)
    return [rows[day] for day in days]


def record_daily_fingerprints(
    conn: Connection,
    data_dir: Path,
    start: date,
    end: date,
    **kwargs: Any,
) -> dict[str, Any]:
    """日终任务入口：表未迁移时跳过；计算异常由调用方按 degraded 处理。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT to_regclass('data_fingerprint'), to_regclass('data_fingerprint_revision')"
        )
        main_table, revision_table = require_row(cur.fetchone())
    if main_table is None or revision_table is None:
        return {"status": "skipped", "reason": "指纹表未迁移"}
    return update_fingerprints(conn, data_dir, start, end, **kwargs)
