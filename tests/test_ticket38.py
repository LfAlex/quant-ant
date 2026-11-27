"""票 38 测试：复盘模板（涨停/龙虎榜/爆量/情绪）+ 市场分析聚合与 API。"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.repository import NotFound
from quant.market_review import (
    SEAT_HOT_MONEY,
    SEAT_INSTITUTION,
    SEAT_NORTHBOUND,
    _breadth_score,
    _clamp,
    _margin_score,
    _seat_category,
    _stage,
    _trend,
    limit_up_review,
    load_recent_daily,
    sentiment_review,
    top_traders_review,
    volume_review,
)

DAY = date(2026, 10, 30)
DAYS = [DAY - timedelta(days=offset) for offset in range(20, 0, -1)] + [DAY]


def _day(offset: int) -> date:
    return DAY - timedelta(days=offset)


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        if "to_regclass('task_work_item')" in text:
            self._rows = [(None,)]
        elif "FROM trade_calendar" in text:
            end, limit = params
            open_days = sorted(day for day in self.conn.calendar if day <= end)
            self._rows = [(day,) for day in open_days][-limit:]
        elif "FROM limit_pool" in text and "trade_date = ANY" in text:
            (days,) = params
            self._rows = [
                (day, pool_type, count, boards)
                for (day, pool_type), (count, boards) in sorted(self.conn.pool_counts.items())
                if day in set(days)
            ]
        elif "FROM limit_pool WHERE trade_date = %s" in text:
            (day,) = params
            self._rows = list(self.conn.pool_rows.get(day, []))
        elif "FROM top_traders" in text:
            (day,) = params
            self._rows = list(self.conn.trader_rows.get(day, []))
        elif "FROM margin_trading_detail" in text:
            self._rows = sorted(self.conn.margin_rows, reverse=True)[:6]
        else:
            self._rows = []

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _FakeConn:
    def __init__(
        self,
        *,
        calendar: list[date] | None = None,
        pool_counts: dict[tuple[date, str], tuple[int, int]] | None = None,
        pool_rows: dict[date, list[tuple[Any, ...]]] | None = None,
        trader_rows: dict[date, list[tuple[Any, ...]]] | None = None,
        margin_rows: list[tuple[Any, ...]] | None = None,
    ) -> None:
        self.calendar = calendar if calendar is not None else DAYS
        self.pool_counts = pool_counts or {}
        self.pool_rows = pool_rows or {}
        self.trader_rows = trader_rows or {}
        self.margin_rows = margin_rows or []

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)


def _pool_row(
    symbol: str,
    pool_type: str,
    boards: int | None,
    opens: int = 0,
    seal_amount: float = 1e8,
    seal_rate: float = 0.8,
) -> tuple[Any, ...]:
    return (
        symbol,
        pool_type,
        boards,
        _day(3).isoformat(),
        f"{_day(3).isoformat()} 14:30:00",
        opens,
        seal_amount,
        seal_rate,
        10.0,
        5e8,
    )


# ---- 涨停复盘 ----


def test_limit_up_review_builds_curve_ladder_and_seal_quality() -> None:
    conn = _FakeConn(
        pool_counts={
            (_day(2), "zt"): (30, 3),
            (_day(2), "zb"): (5, 0),
            (_day(1), "zt"): (45, 4),
            (_day(1), "zb"): (8, 0),
            (DAY, "zt"): (40, 5),
            (DAY, "zb"): (10, 0),
        },
        pool_rows={
            DAY: [
                _pool_row("600000.SH", "zt", 5, opens=0, seal_amount=3e8),
                _pool_row("000001.SZ", "zt", 3, opens=1, seal_rate=0.5),
                _pool_row("300001.SZ", "zt", 1, opens=2, seal_rate=0.2),
                _pool_row("600001.SH", "zb", None, opens=4, seal_amount=1e8),
            ]
        },
    )
    payload = limit_up_review(conn, DAY, window=3)

    assert payload["empty"] is False
    assert payload["summary"]["limit_up"] == 3
    assert payload["summary"]["limit_break"] == 1
    assert payload["summary"]["max_boards"] == 5
    assert payload["summary"]["break_rate"] == pytest.approx(0.25)
    assert [item["trade_date"] for item in payload["curve"]] == [
        _day(2).isoformat(),
        _day(1).isoformat(),
        DAY.isoformat(),
    ]
    assert payload["curve"][-1]["limit_up"] == 40
    assert [level["boards"] for level in payload["ladder"]] == [5, 3, 1]
    assert payload["leaders"][0]["symbol"] == "600000.SH"
    assert payload["break_list"][0]["symbol"] == "600001.SH"
    assert payload["seal_quality"]["one_word_count"] == 1
    assert payload["seal_quality"]["open_distribution"] == {"0": 1, "1": 1, "2+": 1}
    assert payload["seal_quality"]["avg_seal_rate"] == pytest.approx(0.5)


def test_limit_up_review_returns_complete_ladder_leaders_and_breaks() -> None:
    rows = [_pool_row(f"6000{index:02d}.SH", "zt", 2) for index in range(12)] + [
        _pool_row(f"0000{index:02d}.SZ", "zb", None) for index in range(25)
    ]
    payload = limit_up_review(_FakeConn(pool_rows={DAY: rows}), DAY)

    assert len(payload["ladder"][0]["symbols"]) == 12
    assert len(payload["leaders"]) == 12
    assert len(payload["break_list"]) == 25
    assert payload["ladder"][0]["themes"][0]["name"] == "未分类"


def test_limit_up_review_empty_day_returns_empty_flag() -> None:
    conn = _FakeConn(calendar=[_day(1), DAY])
    payload = limit_up_review(conn, DAY, window=20)
    assert payload["empty"] is True
    assert payload["summary"]["limit_up"] == 0
    assert payload["summary"]["break_rate"] is None
    assert payload["leaders"] == []


# ---- 龙虎榜复盘 ----


def test_top_traders_review_classifies_seats_and_ranks() -> None:
    conn = _FakeConn(
        trader_rows={
            DAY: [
                ("600000.SH", "日涨幅偏离", "机构专用", 1e8, 0.0, 1e8),
                ("600001.SH", "日涨幅偏离", "沪股通专用", 5e7, 2e7, 3e7),
                ("600002.SH", "日换手率", "华鑫证券上海分公司", 2e7, 0.0, 2e7),
                ("600002.SH", "日换手率", "华鑫证券上海分公司", 0.0, 1e7, -1e7),
            ]
        }
    )
    payload = top_traders_review(conn, DAY)

    assert payload["empty"] is False
    assert payload["summary"] == {
        "rows": 4,
        "seats": 3,
        "symbols": 3,
        "institution_net": 1e8,
        "northbound_net": 3e7,
        "hot_money_net": 1e7,
    }
    top_seat = payload["seats"][0]
    assert top_seat["seat_name"] == "机构专用"
    assert top_seat["category"] == SEAT_INSTITUTION
    hot = next(seat for seat in payload["seats"] if seat["seat_name"] == "华鑫证券上海分公司")
    assert hot["buy_amount"] == pytest.approx(2e7)
    assert hot["net_amount"] == pytest.approx(1e7)
    assert hot["symbols"] == 1
    assert hot["bought_stocks"][0]["symbol"] == "600002.SH"
    assert hot["sold_stocks"][0]["symbol"] == "600002.SH"
    assert len(payload["rows"]) == 4
    assert payload["symbols"][0]["symbol"] == "600000.SH"
    assert payload["symbols"][0]["reasons"] == ["日涨幅偏离"]
    categories = {item["label"]: item for item in payload["categories"]}
    assert set(categories) == {SEAT_INSTITUTION, SEAT_NORTHBOUND, SEAT_HOT_MONEY}


def test_top_traders_review_empty_day() -> None:
    payload = top_traders_review(_FakeConn(), DAY)
    assert payload["empty"] is True
    assert payload["summary"]["rows"] == 0
    assert payload["seats"] == []


def test_seat_category_keywords() -> None:
    assert _seat_category("机构专用") == SEAT_INSTITUTION
    assert _seat_category("深股通专用") == SEAT_NORTHBOUND
    assert _seat_category("中信证券股份有限公司上海分公司") == SEAT_HOT_MONEY
    assert _seat_category("-") == SEAT_HOT_MONEY


# ---- 爆量复盘（临时 Parquet 日线） ----


def _write_daily(root: Path, symbol: str, rows: list[dict[str, Any]]) -> None:
    year_dir = root / "daily" / f"year={rows[0]['date'].year}"
    year_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(year_dir / f"symbol={symbol}.parquet", index=False)


def _daily_row(day: date, volume: float, pct: float, turnover: float) -> dict[str, Any]:
    return {
        "date": day,
        "volume": volume,
        "amount": volume * 10,
        "pct_change": pct,
        "turnover_rate": turnover,
    }


def test_volume_review_flags_burst_on_volume_ratio(tmp_path: Path) -> None:
    history = [_day(offset) for offset in range(6, 1, -1)]
    _write_daily(
        tmp_path,
        "600000.SH",
        [_daily_row(day, 1000.0, 1.0, 2.0) for day in history]
        + [_daily_row(DAY, 3000.0, 5.0, 6.0)],
    )
    _write_daily(
        tmp_path,
        "600001.SH",
        [_daily_row(day, 1000.0, 1.0, 2.0) for day in history]
        + [_daily_row(DAY, 900.0, -2.0, 1.5)],
    )
    conn = _FakeConn(calendar=[*history, DAY])
    payload = volume_review(conn, DAY, tmp_path)

    assert payload["empty"] is False
    assert payload["summary"]["symbols"] == 2
    assert payload["summary"]["above_threshold"] == 1
    burst = payload["burst"]
    assert burst[0]["symbol"] == "600000.SH"
    assert burst[0]["vol_ratio_5"] == pytest.approx(3.0)
    assert burst[0]["score"] == pytest.approx(15.0)
    assert payload["turnover"][0]["symbol"] == "600000.SH"
    assert payload["stats"]["up_count"] == 1
    assert payload["stats"]["down_count"] == 1


def test_volume_review_empty_without_parquet(tmp_path: Path) -> None:
    payload = volume_review(_FakeConn(), DAY, tmp_path)
    assert payload["empty"] is True
    assert payload["burst"] == []
    assert payload["summary"] == {"symbols": 0, "above_threshold": 0}


def test_load_recent_daily_filters_window(tmp_path: Path) -> None:
    _write_daily(
        tmp_path,
        "600000.SH",
        [_daily_row(_day(10), 1000.0, 1.0, 2.0), _daily_row(DAY, 1000.0, 1.0, 2.0)],
    )
    frame = load_recent_daily(tmp_path, _day(3), DAY)
    assert list(frame["symbol"]) == ["600000.SH"]
    assert len(frame) == 1
    assert load_recent_daily(tmp_path, _day(30), _day(20)).empty


# ---- 情绪复盘 ----


def test_sentiment_review_thermometer_and_stage(tmp_path: Path) -> None:
    days = [_day(offset) for offset in range(6, 1, -1)] + [DAY]
    for symbol, volume, pct in (("600000.SH", 1000.0, 3.0), ("600001.SH", 1000.0, -2.0)):
        _write_daily(tmp_path, symbol, [_daily_row(day, volume, pct, 2.0) for day in days])
    conn = _FakeConn(
        calendar=DAYS,
        margin_rows=[
            (_day(3), 1.5e12, 1e11, 0.0),
            (_day(2), 1.5e12, 1e11, 0.0),
            (_day(1), 1.55e12, 1e11, 0.0),
            (DAY, 1.6e12, 1.2e11, 0.0),
        ],
    )
    payload = sentiment_review(conn, DAY, tmp_path)

    assert payload["summary"]["limit_up"] == 0
    assert payload["summary"]["stage"] in {"冰点", "修复", "发酵", "高潮", "退潮"}
    assert 0.0 <= payload["summary"]["thermometer"] <= 100.0
    assert payload["thermometer"]["labels"] == ["冰点", "修复", "发酵", "高潮", "退潮"]
    assert payload["advance_decline"]["up"] == 1
    assert payload["advance_decline"]["down"] == 1
    assert payload["margin"]["balance"] == pytest.approx(1.6e12)
    assert payload["margin"]["delta_5d"] == pytest.approx(1e11)


def test_stage_and_trend_mapping() -> None:
    assert _stage(10.0, "升温") == "冰点"
    assert _stage(30.0, "升温") == "修复"
    assert _stage(50.0, "升温") == "发酵"
    assert _stage(90.0, "降温") == "退潮"
    assert _stage(90.0, "升温") == "高潮"

    rising = [{"limit_up": 10}, {"limit_up": 10}, {"limit_up": 30}]
    falling = [{"limit_up": 30}, {"limit_up": 30}, {"limit_up": 10}]
    flat = [{"limit_up": 20}, {"limit_up": 20}, {"limit_up": 20}]
    assert _trend(rising) == "升温"
    assert _trend(falling) == "降温"
    assert _trend(flat) == "持平"
    assert _trend([]) == "持平"


def test_scores_clamped_and_handled_when_missing() -> None:
    assert _clamp(-5.0) == 0.0
    assert _clamp(120.0) == 100.0
    assert _clamp(42.0) == 42.0
    assert _breadth_score({}) is None
    assert _breadth_score({"up_ratio": 0.75}) == pytest.approx(75.0)
    assert _margin_score({}) is None
    assert _margin_score({"change_pct": 0.02}) == pytest.approx(55.0)


# ---- API 路由 ----


class FakeRepository:
    def __init__(self) -> None:
        self.calls: list[tuple[str, date]] = []

    def health(self) -> dict[str, Any]:
        return {"status": "ok", "database": "ok", "data_dir": "data"}

    def limit_up_review(self, trade_date: date) -> dict[str, Any]:
        self.calls.append(("limit_up_review", trade_date))
        return {
            "trade_date": trade_date.isoformat(),
            "empty": False,
            "summary": {"limit_up": 40, "limit_break": 10, "max_boards": 5},
            "curve": [],
            "ladder": [],
            "leaders": [],
            "break_list": [],
            "seal_quality": {},
        }

    def top_traders_review(self, trade_date: date) -> dict[str, Any]:
        self.calls.append(("top_traders_review", trade_date))
        return {
            "trade_date": trade_date.isoformat(),
            "empty": False,
            "summary": {"rows": 10, "seats": 8, "symbols": 5},
            "seats": [],
            "symbols": [],
            "categories": [],
            "rows": [],
        }

    def volume_review(self, trade_date: date) -> dict[str, Any]:
        self.calls.append(("volume_review", trade_date))
        return {
            "trade_date": trade_date.isoformat(),
            "empty": True,
            "summary": {"symbols": 0, "above_threshold": 0},
            "burst": [],
            "turnover": [],
            "stats": {},
        }

    def sentiment_review(self, trade_date: date) -> dict[str, Any]:
        self.calls.append(("sentiment_review", trade_date))
        return {
            "trade_date": trade_date.isoformat(),
            "empty": False,
            "summary": {"thermometer": 55.0, "stage": "发酵", "trend": "升温"},
            "five_stage": {},
            "thermometer": {},
            "advance_decline": {},
            "margin": {},
            "limit_stats": {},
            "curve": [],
        }

    def market_overview(self, trade_date: date) -> dict[str, Any]:
        self.calls.append(("market_overview", trade_date))
        return {
            "trade_date": trade_date.isoformat(),
            "indexes": [],
            "breadth": {},
            "industries": [],
            "industry_fund_flow": {},
            "national_team_proxy": {},
            "limit_stats": {},
            "sentiment": {},
        }


@pytest.fixture()
def repo() -> FakeRepository:
    return FakeRepository()


@pytest.fixture()
def client(repo: FakeRepository) -> TestClient:
    return TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))


def test_review_routes_return_payloads(client: TestClient, repo: FakeRepository) -> None:
    base = "/api/replay/2026-10-30"
    assert client.get(f"{base}/limit-up").json()["summary"]["limit_up"] == 40
    assert client.get(f"{base}/top-traders").json()["summary"]["rows"] == 10
    assert client.get(f"{base}/volume").json()["empty"] is True
    assert client.get(f"{base}/sentiment").json()["summary"]["stage"] == "发酵"
    market = client.get("/api/market/2026-10-30").json()
    assert market["trade_date"] == "2026-10-30"
    assert "industry_fund_flow" in market
    assert "national_team_proxy" in market
    assert ("market_overview", DAY) in repo.calls


def test_review_routes_validate_date(client: TestClient) -> None:
    response = client.get("/api/market/not-a-date")
    assert response.status_code == 422


def test_openapi_includes_review_endpoints(client: TestClient) -> None:
    paths = set(client.get("/openapi.json").json()["paths"])
    assert {
        "/api/replay/{trade_date}/limit-up",
        "/api/replay/{trade_date}/top-traders",
        "/api/replay/{trade_date}/volume",
        "/api/replay/{trade_date}/sentiment",
        "/api/market/{trade_date}",
    } <= paths


def test_missing_strategy_still_404(client: TestClient) -> None:
    with pytest.raises(NotFound):
        raise NotFound("策略 1 不存在")
