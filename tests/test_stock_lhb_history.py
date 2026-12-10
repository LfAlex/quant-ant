"""个股龙虎榜历史接口（stock_lhb_history）测试。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.market_review import stock_lhb_history

DAY = date(2026, 11, 27)
PREV = date(2026, 10, 15)
OLDER = date(2026, 9, 3)


class _LhbCursor:
    def __init__(self, conn: _LhbConn) -> None:
        self.conn = conn
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _LhbCursor:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        if "DISTINCT trade_date FROM top_traders" in text:
            symbol, limit = params
            days = sorted({row[0] for row in self.conn.rows if row[1] == symbol}, reverse=True)[
                :limit
            ]
            self._rows = [(day,) for day in days]
        elif "SELECT name FROM stock" in text:
            (symbol,) = params
            name = self.conn.names.get(symbol)
            self._rows = [(name,)] if name is not None else []
        elif "FROM top_traders" in text and "= ANY" in text:
            symbol, days = params
            selected = [row for row in self.conn.rows if row[1] == symbol and row[0] in set(days)]
            selected.sort(key=lambda row: (row[0], abs(row[6] or 0)), reverse=True)
            self._rows = [(row[0], row[2], row[3], row[4], row[5], row[6]) for row in selected]
        else:
            self._rows = []

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _LhbConn:
    def __init__(
        self,
        rows: list[tuple[Any, ...]],
        names: dict[str, str] | None = None,
    ) -> None:
        self.rows = rows
        self.names = names or {}
        self.commits = 0

    def cursor(self) -> _LhbCursor:
        return _LhbCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


def _row(day: date, symbol: str, reason: str, seat: str, buy: float, sell: float) -> tuple:
    return (day, symbol, reason, seat, buy, sell, buy - sell)


def test_history_returns_dates_desc_and_full_seat_rows() -> None:
    conn = _LhbConn(
        [
            _row(DAY, "600000.SH", "日涨幅偏离值达到7%", "国泰海通南京太平南路", 1.2e8, 2e7),
            _row(DAY, "600000.SH", "日涨幅偏离值达到7%", "机构专用", 3e7, 8e7),
            _row(
                PREV,
                "600000.SH",
                "连续三个交易日内涨幅偏离值累计达到20%",
                "沪股通专用",
                5e7,
                1e7,
            ),
            _row(OLDER, "000001.SZ", "日换手率达到20%", "拉萨天团", 1e7, 1e7),
        ],
        {"600000.SH": "浦发银行"},
    )
    payload = stock_lhb_history(conn, "600000.SH")

    assert payload["symbol"] == "600000.SH"
    assert payload["name"] == "浦发银行"
    assert payload["empty"] is False
    assert payload["dates"] == [DAY.isoformat(), PREV.isoformat()]
    assert len(payload["items"]) == 2

    latest = payload["items"][0]
    assert latest["trade_date"] == DAY.isoformat()
    assert latest["reason_scope"] == "单日"
    assert latest["buy_amount"] == pytest.approx(1.5e8)
    assert latest["sell_amount"] == pytest.approx(1e8)
    assert latest["net_amount"] == pytest.approx(5e7)
    assert len(latest["rows"]) == 2
    tags = {row["seat_name"]: row["seat_tag"] for row in latest["rows"]}
    assert tags["国泰海通南京太平南路"] == "作手新一"
    assert tags["机构专用"] == "机构"
    assert all("reason_scope" in row and "category" in row for row in latest["rows"])

    previous = payload["items"][1]
    assert previous["reason_scope"] == "多日累计"
    assert previous["reasons"] == ["连续三个交易日内涨幅偏离值累计达到20%"]


def test_history_summary_only_day_keeps_totals_without_fake_seat() -> None:
    conn = _LhbConn(
        [
            _row(DAY, "600000.SH", "日涨幅偏离值达到7%", "", 1.5e8, 1e8),
            _row(PREV, "600000.SH", "日涨幅偏离值达到7%", "机构专用", 5e7, 1e7),
        ],
        {"600000.SH": "浦发银行"},
    )
    payload = stock_lhb_history(conn, "600000.SH")

    summary_day = payload["items"][0]
    assert summary_day["trade_date"] == DAY.isoformat()
    assert summary_day["buy_amount"] == pytest.approx(1.5e8)
    assert summary_day["net_amount"] == pytest.approx(5e7)
    assert summary_day["rows"] == []

    seat_day = payload["items"][1]
    assert [row["seat_name"] for row in seat_day["rows"]] == ["机构专用"]


def test_history_multi_board_day_exposes_boards_and_picks_single_day() -> None:
    cumulative = "连续三个交易日内，换手率累计达到20%的证券"
    conn = _LhbConn(
        [
            _row(DAY, "002685.SZ", "日换手率达到20%", "", 1.99e8, 2.41e8),
            _row(DAY, "002685.SZ", "日换手率达到20%", "华鑫证券上海分公司", 1e8, 2e7),
            _row(DAY, "002685.SZ", cumulative, "", 4.01e8, 5.33e8),
            _row(DAY, "002685.SZ", cumulative, "华鑫证券上海分公司", 2e8, 5e7),
        ]
    )
    payload = stock_lhb_history(conn, "002685.SZ")

    item = payload["items"][0]
    assert item["board_count"] == 2
    assert item["reasons"] == ["日换手率达到20%", cumulative]
    assert item["reason_scope"] == "单日"
    assert item["buy_amount"] == pytest.approx(1.99e8)
    assert item["sell_amount"] == pytest.approx(2.41e8)
    assert item["net_amount"] == pytest.approx(-0.42e8)
    assert [board["reason_scope"] for board in item["boards"]] == [
        "单日",
        "多日累计",
    ]
    assert [row["seat_name"] for row in item["boards"][0]["rows"]] == [
        "华鑫证券上海分公司",
    ]
    assert item["rows"] == item["boards"][0]["rows"]


def test_history_mixed_day_uses_summary_amount_and_drops_summary_row() -> None:
    conn = _LhbConn(
        [
            _row(DAY, "600000.SH", "日涨幅偏离值达到7%", "", 1.2e8, 3e7),
            _row(DAY, "600000.SH", "日涨幅偏离值达到7%", "机构专用", 8e7, 1e7),
        ]
    )
    payload = stock_lhb_history(conn, "600000.SH")

    item = payload["items"][0]
    assert item["buy_amount"] == pytest.approx(1.2e8)
    assert item["net_amount"] == pytest.approx(9e7)
    assert [row["seat_name"] for row in item["rows"]] == ["机构专用"]


def test_history_empty_for_symbol_without_records() -> None:
    conn = _LhbConn([], {"000001.SZ": "平安银行"})
    payload = stock_lhb_history(conn, "000001.SZ")
    assert payload["empty"] is True
    assert payload["dates"] == []
    assert payload["items"] == []
    assert payload["name"] == "平安银行"


def test_history_respects_limit_and_ignores_other_symbols() -> None:
    conn = _LhbConn(
        [
            _row(DAY, "600000.SH", "日涨幅偏离值达到7%", "席位A", 1e8, 0),
            _row(PREV, "600000.SH", "日涨幅偏离值达到7%", "席位A", 1e8, 0),
            _row(OLDER, "600000.SH", "日涨幅偏离值达到7%", "席位A", 1e8, 0),
            _row(DAY, "000001.SZ", "日涨幅偏离值达到7%", "席位B", 1e8, 0),
        ]
    )
    payload = stock_lhb_history(conn, "600000.SH", limit=2)
    assert payload["dates"] == [DAY.isoformat(), PREV.isoformat()]
    assert all(row["symbol"] == "600000.SH" for item in payload["items"] for row in item["rows"])


class _FakeRepo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def health(self) -> dict[str, Any]:
        return {"status": "ok"}

    def stock_lhb_history(self, symbol: str, limit: int = 20) -> dict[str, Any]:
        self.calls.append((symbol, limit))
        return {"symbol": symbol, "dates": [], "items": [], "empty": True}


def test_lhb_history_route_and_limit_validation() -> None:
    repo = _FakeRepo()
    client = TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))
    response = client.get("/api/stocks/600000.SH/lhb-history?limit=5")
    assert response.status_code == 200
    assert response.json()["symbol"] == "600000.SH"
    assert repo.calls == [("600000.SH", 5)]
    assert client.get("/api/stocks/600000.SH/lhb-history?limit=0").status_code == 422
    assert {"/api/stocks/{symbol}/lhb-history"} <= set(client.get("/openapi.json").json()["paths"])
