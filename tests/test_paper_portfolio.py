"""模拟组合（P0-1）：回放引擎单测 + PG 落库 / API 集成。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pandas as pd
import psycopg
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.core.config import get_settings
from quant.portfolio.paper import (
    PaperSettings,
    PaperTarget,
    rebuild_paper_portfolios,
    simulate_paper,
)
from quant.strategy.config import ExitRules
from quant.strategy.factory import get_factory_config
from quant.strategy.store import save_strategy_config

CAL = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5), date(2024, 1, 8)]


def _bars(prices: dict[str, list[float]], *, zero_open: set[tuple[str, date]] | None = None):
    zero_open = zero_open or set()
    rows = [
        {
            "trade_date": day,
            "symbol": symbol,
            "open": 0.0 if (symbol, day) in zero_open else price,
            "close": price,
        }
        for symbol, closes in prices.items()
        for day, price in zip(CAL, closes, strict=False)
    ]
    return pd.DataFrame(rows)


# ---- 回放引擎单测 ----


def test_next_day_execution_lots_and_normalized_weights():
    settings = PaperSettings(initial_cash=1_000_000)
    frame = _bars({"A": [10] * 5, "B": [20] * 5, "C": [5] * 5})
    signals = {CAL[0]: [PaperTarget("A", 0.5), PaperTarget("B", 0.5), PaperTarget("C", None)]}

    result = simulate_paper(signals, frame, settings, calendar=CAL)

    assert [row["trade_date"] for row in result.nav] == CAL
    assert result.nav[0]["nav"] == pytest.approx(1_000_000)
    assert result.trades and all(trade["trade_date"] == CAL[1] for trade in result.trades)
    assert all(
        trade["quantity"] > 0 and trade["quantity"] % settings.lot_size == 0
        for trade in result.trades
    )
    weights = {row["symbol"]: row["weight"] for row in result.positions}
    assert weights["C"] == pytest.approx(0.25, abs=0.03)
    assert result.nav[-1]["cash"] >= 0
    assert all(row["drawdown"] <= 0 for row in result.nav)
    assert result.metrics["n_trades"] == len(result.trades)


def test_min_commission_applies_to_small_buy():
    settings = PaperSettings(initial_cash=2000, fee=0.0003, slippage=0.0)
    result = simulate_paper(
        {CAL[0]: [PaperTarget("A", 1.0)]},
        _bars({"A": [1.0] * 5}),
        settings,
        calendar=CAL,
    )
    assert result.trades[0]["fee"] == pytest.approx(5.0)


def test_suspended_symbol_skips_execution_without_crashing():
    frame = _bars({"A": [10] * 5}, zero_open={("A", CAL[1])})
    result = simulate_paper(
        {CAL[0]: [PaperTarget("A", 1.0)]},
        frame,
        PaperSettings(initial_cash=100_000),
        calendar=CAL,
    )
    assert all(trade["trade_date"] != CAL[1] for trade in result.trades)
    assert result.nav[1]["cash"] == pytest.approx(100_000)


def test_empty_next_signal_liquidates_whole_position():
    settings = PaperSettings(initial_cash=500_000)
    frame = _bars({"A": [10, 10, 11, 12, 12]})
    result = simulate_paper(
        {CAL[0]: [PaperTarget("A", 1.0)], CAL[2]: []},
        frame,
        settings,
        calendar=CAL,
    )
    buys = [t for t in result.trades if t["side"] == "buy"]
    sells = [t for t in result.trades if t["side"] == "sell"]
    assert len(buys) == 1 and len(sells) == 1
    assert sells[0]["quantity"] == buys[0]["quantity"]
    assert sells[0]["trade_date"] == CAL[3]
    assert sells[0]["fee"] >= 5.0
    assert buys[0]["reason"] == "signal"
    assert sells[0]["reason"] == "rebalance"
    assert sells[0]["cost"] == pytest.approx(10.0, abs=0.01)
    assert sells[0]["holding_days"] == 2


def _ohlc(rows: list[dict]):
    return pd.DataFrame(rows)


def _flat_ohlc(symbol: str, prices: list[float]) -> list[dict]:
    return [
        {
            "trade_date": day,
            "symbol": symbol,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
        }
        for day, price in zip(CAL, prices, strict=False)
    ]


def test_exit_rules_stop_loss_records_reason_cost_and_pnl():
    rows = _flat_ohlc("A", [10, 10, 9.1, 9.1, 9.1])
    rows[2].update({"open": 9.2, "high": 9.2, "low": 8.8})
    result = simulate_paper(
        {CAL[0]: [PaperTarget("A", 1.0)]},
        _ohlc(rows),
        PaperSettings(initial_cash=100_000, slippage=0.0),
        calendar=CAL,
        exit_rules=ExitRules(stop_loss=0.10, take_profit_r=2.0),
    )

    assert len(result.trades) == 2
    sell = result.trades[1]
    assert sell["side"] == "sell"
    assert sell["reason"] == "stop_loss"
    assert sell["trade_date"] == CAL[2]
    assert sell["price"] == pytest.approx(9.0)
    assert sell["cost"] == pytest.approx(10.0)
    assert sell["holding_days"] == 1
    assert sell["pnl"] == pytest.approx((9.0 - 10.0) * sell["quantity"] - sell["fee"], abs=0.01)


def test_exit_rules_take_profit_uses_r_multiple():
    rows = _flat_ohlc("A", [10, 10, 10.6, 10.6, 10.6])
    rows[2].update({"open": 10.5, "high": 12.4, "low": 10.4})
    result = simulate_paper(
        {CAL[0]: [PaperTarget("A", 1.0)]},
        _ohlc(rows),
        PaperSettings(initial_cash=100_000, slippage=0.0),
        calendar=CAL,
        exit_rules=ExitRules(stop_loss=0.10, take_profit_r=2.0),
    )

    sell = result.trades[-1]
    assert sell["side"] == "sell"
    assert sell["reason"] == "take_profit"
    assert sell["price"] == pytest.approx(12.0)


def test_structural_stop_uses_prior_bullish_candle_low():
    rows = _flat_ohlc("A", [10, 10, 10, 10, 10])
    rows[0].update({"open": 9.7, "close": 10.0, "low": 9.5, "high": 10.1})
    rows[3].update({"open": 9.6, "high": 9.7, "low": 9.4, "close": 9.5})
    result = simulate_paper(
        {CAL[0]: [PaperTarget("A", 1.0)]},
        _ohlc(rows),
        PaperSettings(initial_cash=100_000, slippage=0.0),
        calendar=CAL,
        exit_rules=ExitRules(stop_loss_mode="candle_low", take_profit_r=2.0),
    )

    sell = result.trades[-1]
    assert sell["reason"] == "stop_loss"
    assert sell["trade_date"] == CAL[3]
    assert sell["price"] == pytest.approx(9.5)


def test_hold_mode_keeps_dropped_symbol_until_rule_triggers():
    frame = _bars({"A": [10] * 5})
    result = simulate_paper(
        {CAL[0]: [PaperTarget("A", 1.0)], CAL[2]: []},
        frame,
        PaperSettings(initial_cash=100_000),
        calendar=CAL,
        exit_rules=ExitRules(stop_loss=0.5),
    )

    assert len([t for t in result.trades if t["side"] == "buy"]) == 1
    assert not [t for t in result.trades if t["side"] == "sell"]
    assert result.positions and result.positions[0]["symbol"] == "A"


def test_buy_trade_records_signal_reason_in_both_modes():
    signals = {CAL[0]: [PaperTarget("A", 1.0, ("板块强度", "龙头排名"))]}
    frame = _bars({"A": [10] * 5})

    legacy = simulate_paper(signals, frame, PaperSettings(initial_cash=100_000), calendar=CAL)
    hold = simulate_paper(
        signals,
        frame,
        PaperSettings(initial_cash=100_000),
        calendar=CAL,
        exit_rules=ExitRules(stop_loss=0.5),
    )

    for result in (legacy, hold):
        buy = next(t for t in result.trades if t["side"] == "buy")
        assert buy["reason"] == "signal"
        assert buy["signal_reason"] == "板块强度 / 龙头排名"


# ---- PG 集成 ----


SCHEMA = "paper_portfolio_test"
TABLES = (
    "strategy_config",
    "strategy_signal",
    "paper_portfolio",
    "paper_portfolio_nav",
    "paper_portfolio_position",
    "paper_portfolio_trade",
    "stock",
    "factor_registry",
    "market_rule_version",
)


def _connect_with_search_path(url: str):
    def factory() -> psycopg.Connection:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
        with conn.cursor() as cur:
            cur.execute(f"SET search_path TO {SCHEMA}")
        return conn

    return factory


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    conn: psycopg.Connection | None = None
    try:
        admin = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with admin.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑 scripts/bootstrap_db.sql")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(
                f"INSERT INTO {SCHEMA}.market_rule_version SELECT * FROM public.market_rule_version"
            )
        conn = _connect_with_search_path(get_settings().database_url)()
        yield conn
    finally:
        with contextlib.suppress(Exception), admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        admin.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


@pytest.fixture
def clean(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "TRUNCATE paper_portfolio_trade, paper_portfolio_position, paper_portfolio_nav, "
            "paper_portfolio, strategy_signal, strategy_config, stock, factor_registry "
            "RESTART IDENTITY CASCADE"
        )


def _seed_strategy(conn: psycopg.Connection, days: list[date]) -> int:
    saved = save_strategy_config(conn, get_factory_config("龙头战法"), status="active")
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO strategy_signal (strategy_id, trade_date, symbol, weight, reason_codes) "
            "VALUES (%s, %s, %s, %s, %s)",
            [
                (saved.strategy_id, day, symbol, weight, codes)
                for day in days
                for symbol, weight, codes in (
                    ("A", 0.7, '["sector_strength", "leader_rank"]'),
                    ("B", 0.3, '["sector_strength"]'),
                )
            ],
        )
        cur.executemany(
            "INSERT INTO stock (symbol, name, exchange, board, list_date) "
            "VALUES (%s, %s, 'SZ', '主板', '2020-01-01')",
            [("A", "甲公司"), ("B", "乙公司")],
        )
        cur.executemany(
            "INSERT INTO factor_registry (name, display_name, category, func_name) "
            "VALUES (%s, %s, 'tech', 'stub')",
            [("sector_strength", "板块强度"), ("leader_rank", "龙头排名")],
        )
    return saved.strategy_id


def _bars_loader(symbols, start, end):
    frame = _bars({"A": [10.0, 10.2, 10.4, 10.1, 10.6], "B": [20.0, 19.8, 20.2, 20.5, 20.1]})
    return frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)]


def _rebuild(conn: psycopg.Connection, strategy_id: int):
    return rebuild_paper_portfolios(
        conn,
        Path("/nonexistent"),
        trade_date=CAL[-1],
        window_days=len(CAL),
        strategy_ids=[strategy_id],
        bars_loader=_bars_loader,
        benchmark_loader=lambda _name: None,
    )


def test_rebuild_is_idempotent_and_api_reads_back(pg: psycopg.Connection, clean: None):
    strategy_id = _seed_strategy(pg, CAL)

    first = _rebuild(pg, strategy_id)
    assert first[0]["error"] is None
    assert first[0]["nav_days"] == len(CAL)
    assert first[0]["positions"] == 2
    assert first[0]["trades"] > 0

    second = _rebuild(pg, strategy_id)
    assert second[0]["trades"] == first[0]["trades"]
    assert second[0]["nav_days"] == first[0]["nav_days"]

    with pg.cursor() as cur:
        cur.execute(
            "SELECT count(*), sum(quantity) FROM paper_portfolio_trade WHERE portfolio_id = %s",
            (first[0]["portfolio_id"],),
        )
        trade_count = cur.fetchone()
        cur.execute("SELECT name, industry FROM paper_portfolio_position")
        names = cur.fetchall()
        cur.execute("SELECT status, window_days, initial_cash FROM paper_portfolio")
        portfolio = cur.fetchone()
    assert portfolio[0] == "active" and portfolio[1] == len(CAL)
    initial_cash = float(portfolio[2])
    assert names and all(row[0] in {"甲公司", "乙公司"} for row in names)
    assert trade_count[0] > 0

    repo = PgRepository(connect_fn=_connect_with_search_path(get_settings().database_url))
    client = TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))

    listed = client.get("/api/paper/portfolios")
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["position_count"] == 2
    assert items[0]["latest_nav"] is not None

    detail = client.get(f"/api/paper/portfolios/{items[0]['portfolio_id']}")
    assert detail.status_code == 200
    body = detail.json()
    assert len(body["nav"]) == len(CAL)
    assert {row["symbol"] for row in body["positions"]} == {"A", "B"}
    assert body["trades"]
    assert body["latest_trade_date"] == CAL[1].isoformat()
    assert body["nav"][0]["nav"] == pytest.approx(initial_cash)

    symbols = body["symbols"]
    assert {row["symbol"] for row in symbols} == {"A", "B"}
    assert all(row["status"] == "holding" for row in symbols)
    assert all(row["trades"] == row["buys"] + row["sells"] for row in symbols)
    assert all(row["trades"] > 0 for row in symbols)

    portfolio_id = items[0]["portfolio_id"]
    symbol_trades = client.get(f"/api/paper/portfolios/{portfolio_id}/symbols/A/trades")
    assert symbol_trades.status_code == 200
    symbol_items = symbol_trades.json()
    assert symbol_items and {row["symbol"] for row in symbol_items} == {"A"}
    assert any(row["reason"] for row in symbol_items)
    buys = [row for row in symbol_items if row["side"] == "buy"]
    assert buys and all(row["signal_reason"] == "板块强度 / 龙头排名" for row in buys)
    empty = client.get(f"/api/paper/portfolios/{portfolio_id}/symbols/ZZZ/trades")
    assert empty.status_code == 200 and empty.json() == []

    all_trades = client.get(f"/api/paper/portfolios/{portfolio_id}/trades")
    assert all_trades.status_code == 200
    trade_items = all_trades.json()
    assert trade_items and len(trade_items) >= len(symbol_items)
    latest_day = max(row["trade_date"] for row in trade_items)
    latest_only = client.get(
        f"/api/paper/portfolios/{portfolio_id}/trades",
        params={"start": latest_day, "end": latest_day},
    )
    assert latest_only.status_code == 200
    latest_items = latest_only.json()
    assert latest_items and all(row["trade_date"] == latest_day for row in latest_items)
    outside = client.get(
        f"/api/paper/portfolios/{portfolio_id}/trades",
        params={"start": "2023-12-01", "end": "2023-12-31"},
    )
    assert outside.status_code == 200 and outside.json() == []

    missing = client.get("/api/paper/portfolios/999999")
    assert missing.status_code == 404
    missing_trades = client.get("/api/paper/portfolios/999999/trades")
    assert missing_trades.status_code == 404
