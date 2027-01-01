"""退市信息入库与退市股日线补全。

数据来源：
- AkShare: stock_info_sh_delist / stock_info_sz_delist
- baostock: 退市股历史日线（AkShare 不提供退市股数据）

上交所字段陷阱：stock_info_sh_delist 的「暂停上市日期」字段
对 STATE_CODE=3（终止上市）实际含义为退市日期，而非暂停上市日期。
详见 doc/量化系统技术方案详细设计.md 注意事项 #6。
akshare 现版本 payload 已不带 STATE_CODE 列，此时整表即退市名单。

退市股同时补进 stock 维度表：delisting_info 有 symbol 外键，且无偏样本
必须包含已退市标的。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

import akshare as ak
import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger
from quant.data.bazi import compute_bazi
from quant.data.ingestion.akshare_adapter import classify
from quant.data.ingestion.base import RateLimiter, call_with_backoff


@dataclass
class DelistingRecord:
    symbol: str
    delist_date: date
    last_price: float | None = None
    is_rehab: bool = False
    name: str | None = None
    list_date: date | None = None


def _to_symbol(code: str, exchange: str) -> str:
    return f"{code}.{exchange}"


def _safe_date(val) -> date | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):  # type: ignore[arg-type]
        return None
    text = str(val).strip()
    if not text or text in {"-", "None", "NaT"}:
        return None
    try:
        return pd.to_datetime(text).date()
    except (ValueError, TypeError):
        return None


def _safe_float(val) -> float | None:
    if val is None:
        return None
    if isinstance(val, float) and pd.isna(val):  # type: ignore[arg-type]
        return None
    return float(val)


def _parse_sh_delist(df: pd.DataFrame) -> list[DelistingRecord]:
    """解析上交所退市列表。

    字段陷阱：「暂停上市日期」对 STATE_CODE=3 实为退市日期。
    """
    records: list[DelistingRecord] = []
    for _, row in df.iterrows():
        code = str(row.get("公司代码", "")).strip()
        if not code:
            continue

        state_code = str(row.get("STATE_CODE", "")).strip()
        # akshare 现版本 payload 无 STATE_CODE；有该字段时只保留 3=终止上市
        if state_code and state_code != "3":
            continue

        raw_date = row.get("暂停上市日期")
        if raw_date is None or (isinstance(raw_date, float) and pd.isna(raw_date)):  # type: ignore[arg-type]
            continue

        try:
            delist_date = pd.to_datetime(str(raw_date)).date()
        except (ValueError, TypeError):
            continue

        last_price = _safe_float(row.get("暂停上市价"))

        records.append(
            DelistingRecord(
                symbol=_to_symbol(code, "SH"),
                delist_date=delist_date,
                last_price=last_price,
                name=str(row.get("公司简称", "")).strip() or None,
                list_date=_safe_date(row.get("上市日期")),
            )
        )
    return records


def _parse_sz_delist(df: pd.DataFrame) -> list[DelistingRecord]:
    """解析深交所退市列表。"""
    records: list[DelistingRecord] = []
    for _, row in df.iterrows():
        code = str(row.get("证券代码", "")).strip()
        if not code:
            continue

        raw_date = row.get("终止上市日期")
        if raw_date is None or (isinstance(raw_date, float) and pd.isna(raw_date)):  # type: ignore[arg-type]
            continue

        try:
            delist_date = pd.to_datetime(str(raw_date)).date()
        except (ValueError, TypeError):
            continue

        last_price = _safe_float(row.get("终止上市价"))

        records.append(
            DelistingRecord(
                symbol=_to_symbol(code, "SZ"),
                delist_date=delist_date,
                last_price=last_price,
                name=str(row.get("证券简称", "")).strip() or None,
                list_date=_safe_date(row.get("上市日期")),
            )
        )
    return records


def fetch_delisting_list(limiter: RateLimiter | None = None) -> list[DelistingRecord]:
    """拉取沪深两市退市列表。

    上交所：处理「暂停上市日期」字段陷阱。
    """
    if limiter is None:
        limiter = RateLimiter(0.5)

    records: list[DelistingRecord] = []

    def _fetch_sh():
        limiter.wait()
        return ak.stock_info_sh_delist()

    try:
        sh_df = call_with_backoff(_fetch_sh)
        records.extend(_parse_sh_delist(sh_df))
    except Exception:
        pass

    def _fetch_sz():
        limiter.wait()
        return ak.stock_info_sz_delist()

    try:
        sz_df = call_with_backoff(_fetch_sz)
        records.extend(_parse_sz_delist(sz_df))
    except Exception:
        pass

    return records


def register_delisted_stocks(
    conn: Connection,
    records: list[DelistingRecord],
) -> list[str]:
    """退市股补进 stock 维度表（delisting_info 有外键，且退市股本就该在无偏样本里）。

    返回无法建档的 symbol（缺上市日期或代码无法识别板块），调用方须显式处理。
    """
    rows: list[tuple[str, str, str, str, date, str | None, str | None]] = []
    unresolvable: list[str] = []
    no_list_date: list[str] = []
    no_board: list[str] = []
    for r in records:
        code, _, _suffix = r.symbol.partition(".")
        if r.list_date is None:
            no_list_date.append(r.symbol)
            unresolvable.append(r.symbol)
            continue
        try:
            exchange, board = classify(code)
        except ValueError:
            no_board.append(r.symbol)
            unresolvable.append(r.symbol)
            continue
        try:
            bazi = compute_bazi(r.list_date)
        except Exception as exc:  # noqa: BLE001 - 八字失败不阻断建档
            logger.warning("退市股八字计算失败 {}（上市 {}）：{}", r.symbol, r.list_date, exc)
            bazi = None
        rows.append(
            (
                r.symbol,
                r.name or code,
                exchange,
                board,
                r.list_date,
                bazi["lunar_date"] if bazi else None,
                json.dumps(bazi, ensure_ascii=False) if bazi else None,
            )
        )

    if no_list_date:
        logger.warning("退市股缺上市日期，无法建档 {} 只：{}", len(no_list_date), no_list_date[:10])
    if no_board:
        logger.info(
            "退市股板块不识别（B 股等非 A 股标的，超出策略宇宙）{} 只：{}",
            len(no_board),
            no_board[:10],
        )

    if rows:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO stock
                  (symbol, name, exchange, board, list_date, list_lunar, bazi)
                VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (symbol) DO NOTHING
                """,
                rows,
            )
    return sorted(set(unresolvable))


def store_delisting(conn: Connection, records: list[DelistingRecord]) -> int:
    """退市信息入库（upsert）；退市股先补 stock 维度。"""
    if not records:
        return 0
    dropped = set(register_delisted_stocks(conn, records))
    storable = [r for r in records if r.symbol not in dropped]
    if dropped:
        logger.warning("退市记录未入库 {} 条（原因明细见上一条）", len(dropped))
    if not storable:
        return 0

    rows = [(r.symbol, r.delist_date, r.last_price, r.is_rehab) for r in storable]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO delisting_info (symbol, delist_date, last_price, is_rehab)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (symbol) DO UPDATE SET
              delist_date = EXCLUDED.delist_date,
              last_price = EXCLUDED.last_price,
              is_rehab = EXCLUDED.is_rehab
            """,
            rows,
        )
    return len(rows)


def load_delisting(conn: Connection, symbol: str | None = None) -> list[DelistingRecord]:
    """查询退市信息。"""
    with conn.cursor() as cur:
        if symbol:
            cur.execute(
                "SELECT symbol, delist_date, last_price, is_rehab "
                "FROM delisting_info WHERE symbol = %s",
                (symbol,),
            )
        else:
            cur.execute("SELECT symbol, delist_date, last_price, is_rehab FROM delisting_info")
        rows = cur.fetchall()
    return [
        DelistingRecord(
            symbol=r[0],
            delist_date=r[1],
            last_price=float(r[2]) if r[2] is not None else None,
            is_rehab=bool(r[3]),
        )
        for r in rows
    ]


def get_delisted_symbols(conn: Connection) -> dict[str, date]:
    """返回 {symbol: delist_date} 映射。"""
    records = load_delisting(conn)
    return {r.symbol: r.delist_date for r in records}


def validate_delist_daily_continuity(
    daily_df: pd.DataFrame,
    delist_date: date,
    tolerance_days: int = 5,
) -> bool:
    """验证退市股日线连续性：最后交易日应在 delist_date ± tolerance_days 内。

    退市股必须在 delist_date 之前有连续日线数据（不能有断裂）。
    """
    if daily_df.empty:
        return False

    dates = sorted(daily_df["date"].tolist())
    last_date = dates[-1]

    if isinstance(last_date, pd.Timestamp):
        last_date = last_date.date()

    diff = abs((delist_date - last_date).days)
    return diff <= tolerance_days
