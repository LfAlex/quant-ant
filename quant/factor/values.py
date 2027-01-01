"""因子值物化清单、历史回填作业与覆盖率（票 102）。

存储布局：`factor_values/{factor_name}/v{version}/{year}/{trade_date}.parquet`。
旧版本值一个字节不动；同版本同日哈希变化标记漂移并拒绝覆盖。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, LiteralString, cast

import pandas as pd
from psycopg.connection import Connection

from quant.core.db import require_row
from quant.data.fingerprint import PROTOCOL_START
from quant.factor.versions import FactorVersionError, get_factor_version
from quant.lineage import FactorValuesDrift

_LOADABLE_FOR_BACKFILL = ("staging", "active")
_JOB_ACTIVE = ("queued", "running", "paused")
_HASH_VERSION = "factor-values-v1"


class FactorValueError(ValueError):
    code = "FACTOR_VALUE_INVALID"

    def __init__(self, message: str, detail: Mapping[str, Any] | None = None) -> None:
        self.message = message
        self.detail = dict(detail or {})
        super().__init__(f"{self.code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


class FactorValueExists(FactorValueError):
    code = "FACTOR_VALUE_EXISTS"


class BackfillIncomplete(FactorValueError):
    code = "BACKFILL_INCOMPLETE"


class BackfillRunning(FactorValueError):
    code = "BACKFILL_RUNNING"


@dataclass(frozen=True)
class CoverageReport:
    factor_name: str
    version: int
    date_from: date
    date_to: date
    expected_days: int
    available_days: int
    missing_dates: list[date]
    coverage: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor_name": self.factor_name,
            "version": self.version,
            "date_from": self.date_from.isoformat(),
            "date_to": self.date_to.isoformat(),
            "expected_days": self.expected_days,
            "available_days": self.available_days,
            "missing_dates": [item.isoformat() for item in self.missing_dates],
            "coverage": self.coverage,
        }


def factor_value_path(
    data_dir: Path,
    factor_name: str,
    version: int,
    trade_date: date,
) -> Path:
    """版本隔离路径：不同版本目录禁止复用。"""
    if not factor_name or "/" in factor_name or "\\" in factor_name:
        raise FactorValueError(f"非法因子名：{factor_name!r}", {"factor_name": factor_name})
    return (
        Path(data_dir)
        / "factor_values"
        / factor_name
        / f"v{version}"
        / str(trade_date.year)
        / f"{trade_date.isoformat()}.parquet"
    )


def _relative_uri(data_dir: Path, path: Path) -> str:
    return path.relative_to(data_dir).as_posix()


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, pd.Timestamp):
        return value.date()
    try:
        stamp = pd.Timestamp(value)
        return None if stamp is pd.NaT else cast(pd.Timestamp, stamp).date()
    except (TypeError, ValueError):
        return None


def _slice_panel(panel: pd.DataFrame, trade_date: date) -> pd.DataFrame:
    """从宽表（date×symbol）或长表（date/symbol/value）中取单日截面。"""
    empty = pd.DataFrame({"symbol": pd.Series(dtype="object"), "value": pd.Series(dtype="float64")})
    if panel is None or panel.empty:
        return empty
    columns = set(panel.columns)
    if {"symbol", "value"} <= columns:
        long = panel
        date_col = next((name for name in ("date", "trade_date") if name in columns), None)
        if date_col is not None:
            mask = [_as_date(value) == trade_date for value in long[date_col]]
            long = long[mask]
        return (
            cast(pd.DataFrame, long[["symbol", "value"]])
            .dropna(subset=["symbol", "value"])
            .reset_index(drop=True)
            .astype({"symbol": "object"})
        )

    row: pd.Series | None = None
    for idx in panel.index:
        if _as_date(idx) == trade_date:
            row = panel.loc[idx]
            break
    if isinstance(row, pd.DataFrame):
        row = row.iloc[0]
    if row is None:
        return empty
    frame = pd.DataFrame({"symbol": list(panel.columns), "value": row.to_numpy()})
    return frame.dropna(subset=["symbol", "value"]).reset_index(drop=True)


def _canonical_hash(frame: pd.DataFrame, trade_date: date) -> str:
    import hashlib

    rows: list[list[Any]] = []
    if not frame.empty:
        ordered = frame.sort_values("symbol", kind="stable")
        for symbol, value in zip(
            ordered["symbol"].tolist(), ordered["value"].tolist(), strict=False
        ):
            numeric = None if pd.isna(value) else float(value)
            rows.append([str(symbol), None if numeric is None else numeric.hex()])
    payload = {"v": _HASH_VERSION, "trade_date": trade_date.isoformat(), "rows": rows}
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _commit(conn: Connection) -> None:
    if not getattr(conn, "autocommit", True):
        conn.commit()


def _write_panel(path: Path, frame: pd.DataFrame, trade_date: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stored = frame.copy()
    stored["date"] = pd.Timestamp(trade_date)
    stored = cast(pd.DataFrame, stored[["date", "symbol", "value"]]).sort_values(
        "symbol", kind="stable"
    )
    tmp = path.with_suffix(path.suffix + ".tmp")
    stored.to_parquet(tmp, index=False)
    os.replace(tmp, path)


def materialize(
    conn: Connection,
    *,
    factor_name: str,
    version: int,
    trade_date: date,
    panel: pd.DataFrame,
    data_dir: Path,
) -> str:
    """物化单日截面值；同哈希幂等，不同哈希标记漂移且不覆盖旧文件。"""
    frame = _slice_panel(panel, trade_date)
    output_hash = _canonical_hash(frame, trade_date)
    path = factor_value_path(data_dir, factor_name, version, trade_date)
    uri = _relative_uri(data_dir, path)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT output_hash, status FROM factor_value_manifest "
            "WHERE factor_name = %s AND version = %s AND trade_date = %s",
            (factor_name, version, trade_date),
        )
        existing = cur.fetchone()
        if existing is not None and existing[0] != output_hash:
            old_hash = str(existing[0])
            if existing[1] == "drift":
                raise FactorValueExists(
                    f"{factor_name} v{version} {trade_date} 已处于漂移待处理状态，拒绝再次写入",
                    {"old_hash": old_hash, "new_hash": output_hash},
                )
            cur.execute(
                "UPDATE factor_value_manifest SET status = 'drift' "
                "WHERE factor_name = %s AND version = %s AND trade_date = %s",
                (factor_name, version, trade_date),
            )
            raise FactorValuesDrift(factor_name, version, trade_date, old_hash, output_hash)

    _write_panel(path, frame, trade_date)

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO factor_value_manifest
              (factor_name, version, trade_date, uri, row_count, output_hash,
               status, computed_at)
            VALUES (%s, %s, %s, %s, %s, %s, 'ready', now())
            ON CONFLICT (factor_name, version, trade_date) DO UPDATE SET
              uri = EXCLUDED.uri,
              row_count = EXCLUDED.row_count,
              status = 'ready',
              computed_at = EXCLUDED.computed_at
            WHERE factor_value_manifest.output_hash = EXCLUDED.output_hash
            """,
            (factor_name, version, trade_date, uri, len(frame), output_hash),
        )
    _commit(conn)
    return output_hash


def read_panel(
    conn: Connection,
    *,
    factor_name: str,
    version: int,
    date_from: date,
    date_to: date,
    data_dir: Path,
) -> pd.DataFrame:
    """读取已物化的 date×symbol 面板；drift/missing 状态不参与回测。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT trade_date, uri FROM factor_value_manifest "
            "WHERE factor_name = %s AND version = %s AND status = 'ready' "
            "AND trade_date BETWEEN %s AND %s ORDER BY trade_date",
            (factor_name, version, date_from, date_to),
        )
        rows = cur.fetchall()
    if not rows:
        return pd.DataFrame()

    frames = []
    for trade_date, uri in rows:
        path = Path(data_dir) / uri
        if not path.exists():
            raise FactorValueError(
                f"清单指向的因子值文件缺失：{uri}", {"trade_date": trade_date.isoformat()}
            )
        frame = pd.read_parquet(path, columns=["date", "symbol", "value"])
        frames.append(frame)
    combined = pd.concat(frames, ignore_index=True)
    if combined.empty:
        return pd.DataFrame()
    wide = combined.pivot(index="date", columns="symbol", values="value").sort_index()
    wide.index = pd.to_datetime(wide.index)
    return wide


def _open_days(conn: Connection, date_from: date, date_to: date) -> list[date]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT cal_date FROM trade_calendar "
            "WHERE is_open AND cal_date BETWEEN %s AND %s ORDER BY cal_date",
            (date_from, date_to),
        )
        return [row[0] for row in cur.fetchall()]


def coverage(
    conn: Connection,
    *,
    factor_name: str,
    version: int,
    date_from: date,
    date_to: date,
) -> CoverageReport:
    """按交易日历核对覆盖率；缺失日期逐一列出。"""
    expected = _open_days(conn, date_from, date_to)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT trade_date FROM factor_value_manifest "
            "WHERE factor_name = %s AND version = %s AND status = 'ready' "
            "AND trade_date BETWEEN %s AND %s",
            (factor_name, version, date_from, date_to),
        )
        ready = {row[0] for row in cur.fetchall()}
    missing = [item for item in expected if item not in ready]
    available = len(expected) - len(missing)
    ratio = 1.0 if not expected else round(available / len(expected), 6)
    return CoverageReport(
        factor_name=factor_name,
        version=version,
        date_from=date_from,
        date_to=date_to,
        expected_days=len(expected),
        available_days=available,
        missing_dates=missing,
        coverage=ratio,
    )


def require_full_coverage(
    conn: Connection,
    *,
    factor_name: str,
    version: int,
    protocol_start: date,
    protocol_end: date,
    min_coverage: float = 1.0,
) -> CoverageReport:
    """发布前置检查：回填未覆盖协议区间时拒绝。"""
    report = coverage(
        conn,
        factor_name=factor_name,
        version=version,
        date_from=protocol_start,
        date_to=protocol_end,
    )
    if report.missing_dates or report.coverage < min_coverage:
        raise BackfillIncomplete(
            f"{factor_name} v{version} 回填未覆盖协议区间",
            {
                "coverage": report.coverage,
                "min_coverage": min_coverage,
                "missing_dates": [item.isoformat() for item in report.missing_dates[:20]],
                "missing_count": len(report.missing_dates),
            },
        )
    return report


def start_backfill(
    conn: Connection,
    *,
    factor_name: str,
    version: int,
    date_from: date,
    date_to: date,
    actor: str,
    task_id: int | None = None,
    today: date | None = None,
) -> int:
    """建回填作业（queued），同一因子版本不允许并行发起。"""
    today = today or date.today()
    if date_from > date_to:
        raise FactorValueError(
            "回填区间倒置", {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()}
        )
    if date_from < PROTOCOL_START or date_to > today:
        raise FactorValueError(
            "回填区间超出协议范围",
            {
                "protocol_start": PROTOCOL_START.isoformat(),
                "protocol_end": today.isoformat(),
            },
        )
    try:
        pinned = get_factor_version(conn, factor_name, version, allow_staging=True)
    except FactorVersionError as exc:
        raise FactorValueError(exc.message, exc.detail) from exc
    if pinned.status not in _LOADABLE_FOR_BACKFILL:
        raise FactorValueError(
            f"{factor_name} v{version} 状态为 {pinned.status}，不允许回填",
            {"status": pinned.status},
        )

    total = len(_open_days(conn, date_from, date_to))
    with conn.cursor() as cur:
        cur.execute(
            "SELECT job_id, status FROM factor_backfill_job "
            "WHERE factor_name = %s AND version = %s "
            "AND date_from <= %s AND date_to >= %s "
            "AND status = ANY(%s) ORDER BY job_id DESC LIMIT 1",
            (factor_name, version, date_to, date_from, list(_JOB_ACTIVE)),
        )
        running = cur.fetchone()
        if running is not None:
            raise BackfillRunning(
                f"{factor_name} v{version} 已有回填作业运行中",
                {"job_id": running[0], "status": running[1]},
            )

        cur.execute(
            "SELECT job_id, status FROM factor_backfill_job "
            "WHERE factor_name = %s AND version = %s AND date_from = %s AND date_to = %s",
            (factor_name, version, date_from, date_to),
        )
        existing = cur.fetchone()
        if existing is not None:
            job_id, status = existing
            if status == "done":
                return int(job_id)
            cur.execute(
                "UPDATE factor_backfill_job SET status = 'queued', progress_done = 0, "
                "progress_total = %s, task_id = %s, created_by = %s, "
                "created_at = now(), finished_at = NULL WHERE job_id = %s",
                (total, task_id, actor, job_id),
            )
            _commit(conn)
            return int(job_id)

        cur.execute(
            """
            INSERT INTO factor_backfill_job
              (factor_name, version, date_from, date_to, status,
               progress_done, progress_total, task_id, created_by)
            VALUES (%s, %s, %s, %s, 'queued', 0, %s, %s, %s)
            RETURNING job_id
            """,
            (factor_name, version, date_from, date_to, total, task_id, actor),
        )
        job_id = int(require_row(cur.fetchone())[0])
    _commit(conn)
    return job_id


def get_backfill_job(conn: Connection, job_id: int) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT job_id, factor_name, version, date_from, date_to, status, "
            "progress_done, progress_total, task_id, created_by, created_at, finished_at "
            "FROM factor_backfill_job WHERE job_id = %s",
            (job_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "job_id": int(row[0]),
        "factor_name": row[1],
        "version": int(row[2]),
        "date_from": row[3],
        "date_to": row[4],
        "status": row[5],
        "progress_done": int(row[6] or 0),
        "progress_total": int(row[7] or 0),
        "task_id": row[8],
        "created_by": row[9],
        "created_at": row[10],
        "finished_at": row[11],
    }


def _set_job_status(conn: Connection, job_id: int, status: str, **fields: Any) -> None:
    assignments: list[LiteralString] = ["status = %s"]
    values: list[Any] = [status]
    for column, value in fields.items():
        if column != "progress_total":
            raise ValueError(f"不支持的回填字段 {column}")
        assignments.append("progress_total = %s")
        values.append(value)
    if status in ("done", "failed", "cancelled"):
        assignments.append("finished_at = now()")
    values.append(job_id)
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE factor_backfill_job SET {', '.join(assignments)} WHERE job_id = %s",
            tuple(values),
        )
    _commit(conn)


def pause_backfill(conn: Connection, job_id: int) -> None:
    _set_job_status(conn, job_id, "paused")


def resume_backfill(conn: Connection, job_id: int) -> None:
    _set_job_status(conn, job_id, "queued")


def cancel_backfill(conn: Connection, job_id: int) -> None:
    _set_job_status(conn, job_id, "cancelled")


def _pending_dates(
    conn: Connection,
    factor_name: str,
    version: int,
    date_from: date,
    date_to: date,
) -> list[date]:
    expected = _open_days(conn, date_from, date_to)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT trade_date FROM factor_value_manifest "
            "WHERE factor_name = %s AND version = %s AND status = 'ready' "
            "AND trade_date BETWEEN %s AND %s",
            (factor_name, version, date_from, date_to),
        )
        ready = {row[0] for row in cur.fetchall()}
    return [item for item in expected if item not in ready]


def _shards(dates: Iterable[date]) -> list[list[date]]:
    buckets: dict[tuple[int, int], list[date]] = {}
    for item in dates:
        buckets.setdefault((item.year, (item.month - 1) // 3 + 1), []).append(item)
    return [sorted(buckets[key]) for key in sorted(buckets)]


ComputeFn = Callable[[str, int, date, date], pd.DataFrame]


def run_backfill(
    conn: Connection,
    job_id: int,
    *,
    compute: ComputeFn,
    data_dir: Path,
) -> dict[str, Any]:
    """执行回填作业；按年/季分片、逐日物化、可断点续跑。"""
    job = get_backfill_job(conn, job_id)
    if job is None:
        raise FactorValueError(f"回填作业不存在：{job_id}", {"job_id": job_id})
    if job["status"] in ("done", "cancelled", "failed"):
        return job
    if job["status"] == "paused":
        return job

    factor_name = str(job["factor_name"])
    version = int(job["version"])
    date_from = job["date_from"]
    date_to = job["date_to"]
    with conn.cursor() as cur:
        cur.execute(
            "SELECT job_id FROM factor_backfill_job WHERE status = 'running' "
            "AND job_id <> %s LIMIT 1",
            (job_id,),
        )
        running = cur.fetchone()
    if running is not None:
        raise BackfillRunning("已有其他回填作业运行中（并发上限 1）", {"job_id": running[0]})
    # queued + 零进度视为显式重跑：重算全部交易日以发现同版本漂移；
    # running 态则按 manifest 断点续跑，跳过已完成日期。
    recompute_all = job["status"] == "queued" and job["progress_done"] == 0
    _set_job_status(conn, job_id, "running", progress_total=job["progress_total"])

    if recompute_all:
        pending = _open_days(conn, date_from, date_to)
    else:
        pending = _pending_dates(conn, factor_name, version, date_from, date_to)
    done = job["progress_done"]
    total = max(job["progress_total"], done + len(pending))
    if total != job["progress_total"]:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE factor_backfill_job SET progress_total = %s WHERE job_id = %s",
                (total, job_id),
            )
        _commit(conn)

    try:
        for shard in _shards(pending):
            current = conn.execute(
                "SELECT status FROM factor_backfill_job WHERE job_id = %s", (job_id,)
            ).fetchone()
            if current is None or current[0] in ("paused", "cancelled"):
                return get_backfill_job(conn, job_id) or {}
            panel = compute(factor_name, version, shard[0], shard[-1])
            for trade_date in shard:
                materialize(
                    conn,
                    factor_name=factor_name,
                    version=version,
                    trade_date=trade_date,
                    panel=panel,
                    data_dir=data_dir,
                )
                done += 1
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE factor_backfill_job SET progress_done = %s WHERE job_id = %s",
                        (done, job_id),
                    )
            _commit(conn)
    except Exception:
        _set_job_status(conn, job_id, "failed")
        raise

    _set_job_status(conn, job_id, "done")
    return get_backfill_job(conn, job_id) or {}
