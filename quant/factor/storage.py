"""因子值 Parquet 分区存储与增量重算。

布局：data/factors/{factor_id}/date=YYYY-MM-DD.parquet
增量重算：只影响新交易日，历史值不变。
DuckDB 可查。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd


def factor_path(data_dir: Path, factor_name: str, dt: date) -> Path:
    """因子值文件路径：data/factors/{factor_name}/date=YYYY-MM-DD.parquet。"""
    return data_dir / "factors" / factor_name / f"date={dt.strftime('%Y-%m-%d')}.parquet"


def store_factor_values(
    data_dir: Path,
    factor_name: str,
    values: pd.DataFrame,
) -> int:
    """存储因子截面值（date × symbol）。

    按日期分区写入。每行一个 symbol，列为 date + symbol + value。
    """
    if values.empty:
        return 0

    total = 0
    for dt in values.index:
        row = values.loc[dt].dropna()
        if row.empty:
            continue

        path = factor_path(data_dir, factor_name, dt)
        path.parent.mkdir(parents=True, exist_ok=True)

        df = pd.DataFrame(
            {
                "date": dt,
                "symbol": row.index,
                "value": row.values,
            }
        )
        df.to_parquet(path, index=False)
        total += len(df)

    return total


def load_factor_values(
    data_dir: Path,
    factor_name: str,
    start: date | None = None,
    end: date | None = None,
) -> pd.DataFrame:
    """加载因子值，返回 date × symbol 截面表。"""
    factor_dir = data_dir / "factors" / factor_name
    if not factor_dir.exists():
        return pd.DataFrame()

    frames = []
    for path in sorted(factor_dir.glob("date=*.parquet")):
        dt_str = path.stem.replace("date=", "")
        try:
            dt = date.fromisoformat(dt_str)
        except ValueError:
            continue

        if start and dt < start:
            continue
        if end and dt > end:
            continue

        df = pd.read_parquet(path)
        frames.append(df)

    if not frames:
        return pd.DataFrame()

    all_data = pd.concat(frames, ignore_index=True)
    pivot = all_data.pivot(index="date", columns="symbol", values="value")
    return pivot.sort_index()


def get_stored_dates(data_dir: Path, factor_name: str) -> list[date]:
    """获取已存储的日期列表。"""
    factor_dir = data_dir / "factors" / factor_name
    if not factor_dir.exists():
        return []

    dates = []
    for path in factor_dir.glob("date=*.parquet"):
        dt_str = path.stem.replace("date=", "")
        try:
            dates.append(date.fromisoformat(dt_str))
        except ValueError:
            continue
    return sorted(dates)


def incremental_compute(
    data_dir: Path,
    factor_name: str,
    new_values: pd.DataFrame,
) -> pd.DataFrame:
    """增量重算：只写入新日期，历史值不变。

    返回实际写入的日期列表。
    """
    stored_dates = set(get_stored_dates(data_dir, factor_name))

    new_dates = set()
    for idx in new_values.index:
        if isinstance(idx, pd.Timestamp):
            new_dates.add(idx.date())
        else:
            new_dates.add(idx)

    dates_to_write = new_dates - stored_dates
    if not dates_to_write:
        return pd.DataFrame()

    mask = []
    for idx in new_values.index:
        if isinstance(idx, pd.Timestamp):
            mask.append(idx.date() in dates_to_write)
        else:
            mask.append(idx in dates_to_write)

    values_to_store = new_values.loc[mask]
    store_factor_values(data_dir, factor_name, values_to_store)
    return values_to_store


def query_factor_duckdb(
    data_dir: Path,
    factor_name: str,
    symbols: list[str] | None = None,
    start: date | None = None,
    end: date | None = None,
) -> pd.DataFrame:
    """使用 DuckDB 查询因子值（hive_partitioning）。"""
    try:
        import duckdb
    except ImportError:
        raise RuntimeError("DuckDB 未安装，无法执行查询") from None

    factor_dir = data_dir / "factors" / factor_name
    if not factor_dir.exists():
        return pd.DataFrame()

    pattern = str(factor_dir / "date=*.parquet")

    conditions = []
    params = []
    if symbols:
        placeholders = ", ".join(["?"] * len(symbols))
        conditions.append(f"symbol IN ({placeholders})")
        params.extend(symbols)
    if start:
        conditions.append("date >= ?")
        params.append(start)
    if end:
        conditions.append("date <= ?")
        params.append(end)

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    query = f"""
        SELECT date, symbol, value
        FROM read_parquet('{pattern}', hive_partitioning=true)
        {where_clause}
        ORDER BY date, symbol
    """

    conn = duckdb.connect()
    try:
        result = conn.execute(query, params).fetchdf()
    finally:
        conn.close()

    return result
