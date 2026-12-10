"""票 67 回归：股票池与时间窗接缝。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime
from zoneinfo import ZoneInfo

import psycopg
import pytest

from quant.core.config import get_settings
from quant.data.social.pool import (
    collect_social_candidates,
    resolve_social_universe,
    resolve_symbol_pool,
)
from quant.data.social.universe import sync_social_universe
from scripts.ingest_social import within_window

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "ticket67_pool_test"
BIZ_DATE = date(2026, 11, 27)


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in (
                "watchlist_group",
                "watchlist_item",
                "strategy_signal",
                "stock",
                "limit_pool",
                "top_traders",
                "social_stock_rank",
                "social_universe",
            ):
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在")
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(f"SET search_path TO {SCHEMA}")
            cur.execute(
                "TRUNCATE watchlist_item, watchlist_group, strategy_signal, "
                "limit_pool, top_traders, social_stock_rank, social_universe"
            )
            cur.execute("INSERT INTO watchlist_group (group_id, name) VALUES (999, 'test')")
            cur.execute("INSERT INTO watchlist_item (symbol, group_id) VALUES ('000001.SZ', 999)")
            cur.execute(
                "INSERT INTO strategy_signal (trade_date, symbol) VALUES (%s, '600519.SH')",
                (BIZ_DATE,),
            )
            cur.executemany(
                "INSERT INTO limit_pool (trade_date, symbol, pool_type, consec_boards) "
                "VALUES (%s, %s, %s, %s)",
                [
                    (BIZ_DATE, "300750.SZ", "zt", 2),
                    (BIZ_DATE, "601001.SH", "zt", 1),  # 首板：不采集
                ],
            )
            cur.execute(
                "INSERT INTO top_traders (trade_date, symbol, reason, seat_name) "
                "VALUES (%s, '002594.SZ', '日涨幅', '某席位')",
                (BIZ_DATE,),
            )
            cur.executemany(
                "INSERT INTO social_stock_rank "
                "(platform, board, rank_date, symbol, rank) VALUES (%s, %s, %s, %s, %s)",
                [
                    ("taoguba", "popular_24h", BIZ_DATE, "000858.SZ", 3),
                    ("ths", "hot_day", BIZ_DATE, "601318.SH", 1),
                    # 晚于交易日的榜单不能用（PIT）；更早一期也要被最新一期覆盖。
                    ("ths", "hot_day", BIZ_DATE.replace(day=28), "000333.SZ", 1),
                    ("ths", "hot_day", BIZ_DATE.replace(day=26), "000651.SZ", 1),
                    ("ths", "hot_day", BIZ_DATE, "bad-code", 9),
                ],
            )
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


def test_window_rejects_night_hours() -> None:
    assert within_window(datetime(2026, 11, 27, 15, 0, tzinfo=SHANGHAI), "08:00-23:30")
    assert not within_window(datetime(2026, 11, 27, 2, 0, tzinfo=SHANGHAI), "08:00-23:30")
    assert not within_window(datetime(2026, 11, 27, 23, 59, tzinfo=SHANGHAI), "08:00-23:30")
    assert within_window(datetime(2026, 11, 27, 2, 0, tzinfo=SHANGHAI), "invalid")


def test_pool_prioritizes_watchlist_and_signals(pg: psycopg.Connection) -> None:
    # data_dir=None → 跳过成交额来源，只验证优先级与去重
    pool = resolve_symbol_pool(pg, BIZ_DATE, limit=5, data_dir=None)
    assert pool[:2] == ["000001.SZ", "600519.SH"]
    assert len(pool) == len(set(pool))
    assert len(pool) <= 5


def test_pool_respects_limit(pg: psycopg.Connection) -> None:
    pool = resolve_symbol_pool(pg, BIZ_DATE, limit=1, data_dir=None)
    assert pool == ["000001.SZ"]


def test_universe_merges_review_watchlist_and_hot_rank(pg: psycopg.Connection) -> None:
    """任务一宇宙 = 复盘相关个股 + 自选/信号 + 双平台人气榜；data_dir=None 跳过爆量来源。"""
    universe = resolve_social_universe(
        pg,
        BIZ_DATE,
        data_dir=None,
        rank_platforms=["taoguba", "ths"],
    )
    assert universe == [
        "000001.SZ",  # 自选
        "600519.SH",  # 日终信号
        "300750.SZ",  # 涨停复盘
        "002594.SZ",  # 龙虎榜复盘
        "000858.SZ",  # 淘股吧人气榜
        "601318.SH",  # 同花顺热榜
    ]


def test_universe_rank_is_pit_and_filters_bad_symbols(pg: psycopg.Connection) -> None:
    universe = resolve_social_universe(
        pg, BIZ_DATE, data_dir=None, rank_platforms=["taoguba", "ths"]
    )
    assert "000333.SZ" not in universe  # 晚于交易日的榜单不可用
    assert "000651.SZ" not in universe  # 同口径取最新一期，不被旧榜单回填
    assert "bad-code" not in universe


def test_universe_can_be_capped(pg: psycopg.Connection) -> None:
    universe = resolve_social_universe(
        pg, BIZ_DATE, data_dir=None, rank_platforms=["taoguba", "ths"], limit=3
    )
    assert universe == ["000001.SZ", "600519.SH", "300750.SZ"]


def test_universe_excludes_first_board(pg: psycopg.Connection) -> None:
    """首板每天几百只，不进入采集宇宙；连板 >= 2 才采。"""
    universe = resolve_social_universe(
        pg, BIZ_DATE, data_dir=None, rank_platforms=["taoguba", "ths"]
    )
    assert "601001.SH" not in universe
    assert "300750.SZ" in universe


def test_candidates_are_grouped_by_source(pg: psycopg.Connection) -> None:
    candidates = collect_social_candidates(
        pg, BIZ_DATE, data_dir=None, rank_platforms=["taoguba", "ths"]
    )
    assert candidates["limit_pool"] == ["300750.SZ"]
    assert candidates["lhb"] == ["002594.SZ"]
    assert candidates["volume"] == []
    assert candidates["hot_rank"] == ["000858.SZ", "601318.SH"]


def test_sync_retains_recent_and_removes_stale(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO social_universe "
            "(symbol, first_selected, last_selected, sources) "
            "VALUES (%s, %s, %s, %s::jsonb)",
            [
                ("000001.SZ", date(2026, 11, 1), date(2026, 11, 25), '["watchlist"]'),
                ("600000.SH", date(2026, 10, 1), date(2026, 10, 28), '["hot_rank"]'),
                ("601001.SH", date(2026, 11, 26), date(2026, 11, 26), '["limit_pool"]'),
            ],
        )

    result = sync_social_universe(pg, BIZ_DATE, {"limit_pool": ["300750.SZ"]}, keep_days=10)

    assert result["symbols"] == ["300750.SZ", "601001.SH", "000001.SZ"]
    assert result["selected"] == 1
    assert result["retained"] == 2
    assert result["removed"] == 1

    with pg.cursor() as cur:
        cur.execute("SELECT first_selected FROM social_universe WHERE symbol = %s", ("000001.SZ",))
        assert cur.fetchone()[0] == date(2026, 11, 1)
        cur.execute("SELECT count(*) FROM social_universe WHERE symbol = '600000.SH'")
        assert cur.fetchone()[0] == 0

    again = sync_social_universe(pg, BIZ_DATE, {"limit_pool": ["300750.SZ"]}, keep_days=10)
    assert again["symbols"] == result["symbols"]
    assert again["removed"] == 0


def test_sync_dry_run_does_not_write(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM social_universe")
        before = cur.fetchone()[0]

    result = sync_social_universe(pg, BIZ_DATE, {"lhb": ["002594.SZ"]}, keep_days=10, dry_run=True)

    assert result["symbols"] == ["002594.SZ"]
    assert result["removed"] == 0
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM social_universe")
        assert cur.fetchone()[0] == before
