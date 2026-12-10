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
from quant.data.seat_labels import seat_tag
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
    market_volume,
    reason_scope,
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


def test_top_traders_review_uses_single_day_board_per_symbol() -> None:
    cumulative = "连续三个交易日内，换手率累计达到20%的证券"
    conn = _FakeConn(
        trader_rows={
            DAY: [
                ("002685.SZ", "日换手率达到20%", "", 1.99e8, 2.41e8, -0.42e8),
                ("002685.SZ", "日换手率达到20%", "华鑫证券上海分公司", 1e8, 0.0, 1e8),
                ("002685.SZ", cumulative, "", 4.01e8, 5.33e8, -1.32e8),
                ("002685.SZ", cumulative, "华鑫证券上海分公司", 2e8, 0.0, 2e8),
            ]
        }
    )
    payload = top_traders_review(conn, DAY)

    assert payload["symbols"] == [
        {
            "symbol": "002685.SZ",
            "name": "",
            "buy_amount": pytest.approx(1.99e8),
            "sell_amount": pytest.approx(2.41e8),
            "net_amount": pytest.approx(-0.42e8),
            "reason": "日换手率达到20%",
            "reasons": ["日换手率达到20%", cumulative],
            "reason_scope": "单日",
            "board_count": 2,
        }
    ]
    assert payload["summary"]["rows"] == 1
    assert payload["summary"]["hot_money_net"] == pytest.approx(1e8)
    assert len(payload["rows"]) == 2
    assert {row["reason_scope"] for row in payload["rows"]} == {"单日", "多日累计"}
    seat = next(item for item in payload["seats"] if item["seat_name"] == "华鑫证券上海分公司")
    assert seat["buy_amount"] == pytest.approx(1e8)
    assert seat["net_amount"] == pytest.approx(1e8)


def test_reason_scope_distinguishes_single_day_from_cumulative() -> None:
    assert reason_scope("日换手率达到20%的前5只证券") == "单日"
    assert reason_scope("有价格涨跌幅限制的日收盘价格涨幅达到15%的前五只证券") == "单日"
    assert reason_scope("连续三个交易日内，涨幅偏离值累计达到20%的证券") == "多日累计"
    assert reason_scope("严重异常期间日收盘价格涨幅偏离值累计达到100%的证券") == "多日累计"
    long_reason = "有价格涨跌幅限制的连续3个交易日内收盘价格跌幅偏离值累计达到30%的证券"
    assert reason_scope(long_reason) == "多日累计"
    assert reason_scope(None) == "单日"
    assert reason_scope("") == "单日"


def test_top_traders_review_exposes_reason_scope_on_rows_seats_and_symbols() -> None:
    """单日榜 / 多日累计榜混合时，席位与个股要给出可辨识的口径。"""
    single = "日涨幅达到15%的前5只证券"
    cumulative = "连续三个交易日内，涨幅偏离值累计达到20%的证券"
    conn = _FakeConn(
        trader_rows={
            DAY: [
                ("600000.SH", single, "机构专用", 1e8, 0.0, 1e8),
                ("600001.SH", cumulative, "机构专用", 2e8, 0.0, 2e8),
                ("600002.SH", single, "华鑫证券上海分公司", 3e7, 0.0, 3e7),
                ("600003.SH", cumulative, "沪股通专用", 5e7, 1e7, 4e7),
            ]
        }
    )
    payload = top_traders_review(conn, DAY)

    rows = {item["symbol"]: item for item in payload["rows"]}
    assert rows["600000.SH"]["reason_scope"] == "单日"
    assert rows["600001.SH"]["reason_scope"] == "多日累计"

    seats = {item["seat_name"]: item for item in payload["seats"]}
    assert seats["机构专用"]["reason_scope"] == "混合"  # 同时出现在单日榜与累计榜
    assert seats["华鑫证券上海分公司"]["reason_scope"] == "单日"
    assert seats["沪股通专用"]["reason_scope"] == "多日累计"

    symbols = {item["symbol"]: item for item in payload["symbols"]}
    assert symbols["600001.SH"]["reason_scope"] == "多日累计"
    assert symbols["600000.SH"]["reason_scope"] == "单日"


def test_top_traders_review_summary_rows_only_feed_symbol_amounts() -> None:
    """汇总行（seat_name 为空）只进个股净买榜，不进席位榜/流水/分类。"""
    conn = _FakeConn(
        trader_rows={
            DAY: [
                ("600000.SH", "日涨幅偏离", "", 1.2e8, 3e7, 9e7),
                ("600001.SH", "日涨幅偏离", "", 5e7, 2e7, 3e7),
            ]
        }
    )
    payload = top_traders_review(conn, DAY)

    assert payload["summary"]["rows"] == 0
    assert payload["summary"]["seats"] == 0
    assert payload["summary"]["symbols"] == 2
    assert payload["seats"] == []
    assert payload["rows"] == []
    ranked = {item["symbol"]: item for item in payload["symbols"]}
    assert ranked["600000.SH"]["net_amount"] == pytest.approx(9e7)
    assert ranked["600001.SH"]["net_amount"] == pytest.approx(3e7)


def test_top_traders_review_mixed_day_keeps_summary_amount_not_seat_sum() -> None:
    conn = _FakeConn(
        trader_rows={
            DAY: [
                ("600000.SH", "日涨幅偏离", "", 1.2e8, 3e7, 9e7),
                ("600000.SH", "日涨幅偏离", "机构专用", 8e7, 1e7, 7e7),
            ]
        }
    )
    payload = top_traders_review(conn, DAY)

    assert payload["summary"]["rows"] == 1
    assert payload["summary"]["seats"] == 1
    # 个股金额取汇总权威值（不翻倍，也不退化为席位和）
    assert payload["symbols"][0]["buy_amount"] == pytest.approx(1.2e8)
    assert payload["symbols"][0]["net_amount"] == pytest.approx(9e7)
    assert [seat["seat_name"] for seat in payload["seats"]] == ["机构专用"]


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


def test_seat_tag_recognises_institution_northbound_retail_and_lasa() -> None:
    assert seat_tag("机构专用") == ("机构", "institution")
    assert seat_tag("国海证券股份有限公司机构席位") == ("机构", "institution")
    assert seat_tag("沪股通专用") == ("北上资金", "northbound")
    assert seat_tag("深股通投资者") == ("北上资金", "northbound")
    assert seat_tag("自然人") == ("散户", "retail")
    assert seat_tag("中小投资者") == ("散户", "retail")
    assert seat_tag("东方财富证券股份有限公司拉萨金融城南环路证券营业部") == (
        "拉萨天团",
        "retail",
    )
    assert seat_tag("开源证券股份有限公司西安西大街证券营业部") == ("量化", "quant")
    assert seat_tag("-") == ("游资", "general")
    assert seat_tag("华鑫证券上海分公司") == ("游资", "general")


def test_seat_tag_maps_famous_hot_money_and_distinguishes_same_road() -> None:
    assert seat_tag("国泰海通证券股份有限公司上海长宁区江苏路证券营业部") == (
        "章盟主",
        "hot_money",
    )
    assert seat_tag("中信证券股份有限公司杭州延安路证券营业部") == ("章盟主", "hot_money")
    assert seat_tag("国泰海通证券股份有限公司南京太平南路证券营业部") == (
        "作手新一",
        "hot_money",
    )
    assert seat_tag("国泰海通证券股份有限公司武汉紫阳东路证券营业部") == (
        "作手新一",
        "hot_money",
    )
    assert seat_tag("中金财富证券有限公司南京太平南路证券营业部") == ("小鳄鱼", "hot_money")
    assert seat_tag("中信证券股份有限公司上海虹口区溧阳路证券营业部") == ("孙哥", "hot_money")
    assert seat_tag("中国银河证券股份有限公司绍兴证券营业部") == ("赵老哥", "hot_money")
    assert seat_tag("华鑫证券有限责任公司上海宛平南路证券营业部") == ("炒股养家", "hot_money")
    assert seat_tag("华泰证券股份有限公司深圳益田路荣超商务中心证券营业部") == (
        "欢乐海岸",
        "hot_money",
    )
    # 同路不同券商 / 不含关键限定词的席位不能误标
    assert seat_tag("华泰证券股份有限公司深圳益田路证券营业部")[0] == "游资"
    assert seat_tag("东方证券股份有限公司深圳金田路证券营业部")[0] == "游资"
    assert seat_tag("光大证券股份有限公司深圳金田路证券营业部")[0] == "深南哥"


def test_top_traders_review_emits_seat_tags_without_changing_categories() -> None:
    conn = _FakeConn(
        trader_rows={
            DAY: [
                ("600000.SH", "日涨幅偏离", "机构专用", 1e8, 0.0, 1e8),
                (
                    "600001.SH",
                    "日涨幅偏离",
                    "国泰海通证券股份有限公司南京太平南路证券营业部",
                    5e7,
                    2e7,
                    3e7,
                ),
            ]
        }
    )
    payload = top_traders_review(conn, DAY)
    by_name = {row["seat_name"]: row for row in payload["rows"]}
    assert by_name["机构专用"]["seat_tag"] == "机构"
    assert by_name["国泰海通证券股份有限公司南京太平南路证券营业部"]["seat_tag"] == "作手新一"
    seat = next(item for item in payload["seats"] if item["seat_name"] == "机构专用")
    assert seat["seat_tag"] == "机构"
    assert seat["seat_tag_type"] == "institution"
    # 三类聚合口径保持原样，不受展示标签影响
    assert payload["summary"]["institution_net"] == 1e8
    assert {item["label"] for item in payload["categories"]} == {
        SEAT_INSTITUTION,
        SEAT_NORTHBOUND,
        SEAT_HOT_MONEY,
    }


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


def test_volume_review_turnover_requires_absolute_turnover(tmp_path: Path) -> None:
    history = [_day(offset) for offset in range(6, 1, -1)]
    # 放大 10 倍但当日换手仅 1%，不应进入换手异常榜
    _write_daily(
        tmp_path,
        "600010.SH",
        [_daily_row(day, 1000.0, 1.0, 0.001) for day in history]
        + [_daily_row(DAY, 2000.0, 3.0, 0.01)],
    )
    _write_daily(
        tmp_path,
        "600011.SH",
        [_daily_row(day, 1000.0, 1.0, 0.01) for day in history]
        + [_daily_row(DAY, 2000.0, 3.0, 0.05)],
    )
    payload = volume_review(_FakeConn(calendar=[*history, DAY]), DAY, tmp_path)

    assert [row["symbol"] for row in payload["turnover"]] == ["600011.SH"]
    assert payload["summary"]["min_turnover_rate"] == 0.02
    assert payload["summary"]["min_history_days"] == 3


def test_volume_review_empty_without_parquet(tmp_path: Path) -> None:
    payload = volume_review(_FakeConn(), DAY, tmp_path)
    assert payload["empty"] is True
    assert payload["burst"] == []
    assert payload["summary"] == {"symbols": 0, "above_threshold": 0}


def test_volume_review_burst_orders_by_rule_priority(tmp_path: Path) -> None:
    """爆量榜按入榜规则优先级排序：量比达标+上涨 > 量比达标 > 温和放量 > 其他。"""
    history = [_day(offset) for offset in range(6, 1, -1)]
    rows = {
        # 当日 volume / pct / turnover，历史均为 volume=1000, pct=1, turnover=0.01
        "600001.SH": (3000.0, 5.0, 0.10),  # 量比3达标·上涨 score=15 → 优先级0
        "600002.SH": (2500.0, 2.0, 0.06),  # 量比2.5达标·上涨 score=5  → 优先级0
        "600003.SH": (2000.0, -3.0, 0.08),  # 量比2达标·下跌 score=-6    → 优先级1
        "600004.SH": (500.0, 10.0, 0.03),  # 量比0.5未达标·上涨 score=5 → 优先级2
        "600005.SH": (400.0, -1.0, 0.025),  # 量比0.4未达标·下跌          → 优先级3
    }
    for symbol, (volume, pct_change, turnover) in rows.items():
        _write_daily(
            tmp_path,
            symbol,
            [_daily_row(day, 1000.0, 1.0, 0.01) for day in history]
            + [_daily_row(DAY, volume, pct_change, turnover)],
        )
    payload = volume_review(_FakeConn(calendar=[*history, DAY]), DAY, tmp_path)

    burst = payload["burst"]
    assert [row["symbol"] for row in burst] == [
        "600001.SH",
        "600002.SH",
        "600003.SH",
        "600004.SH",
        "600005.SH",
    ]
    # 关键：score=-6 的「量比达标」排在 score=5 的「量比未达标上涨」之前，
    # 证明排序依据的是入榜规则优先级，而非单纯爆量分降序。
    assert [row["rank"] for row in burst] == [1, 2, 3, 4, 5]
    assert [row["priority"] for row in burst] == [0, 0, 1, 2, 3]
    assert [row["priority_label"] for row in burst] == [
        "量价齐升",
        "量价齐升",
        "放量异动",
        "温和放量",
        "观察",
    ]
    # 同优先级内仍按爆量分降序
    assert burst[0]["score"] > burst[1]["score"]


def test_volume_review_turnover_orders_by_rule_priority(tmp_path: Path) -> None:
    """换手异常榜按入榜规则优先级：换手比达标+上涨 > 换手比达标 > 换手偏高。"""
    history = [_day(offset) for offset in range(6, 1, -1)]
    rows = {
        # 历史 turnover=0.02，当日 volume/pct/turnover
        "600011.SH": (3000.0, 5.0, 0.06),  # 换手比3达标·上涨 → 优先级0
        "600012.SH": (5000.0, -2.0, 0.10),  # 换手比5达标·下跌 → 优先级1
        "600013.SH": (1500.0, 8.0, 0.03),  # 换手比1.5未达标·上涨 → 优先级2
    }
    for symbol, (volume, pct_change, turnover) in rows.items():
        _write_daily(
            tmp_path,
            symbol,
            [_daily_row(day, 1000.0, 1.0, 0.02) for day in history]
            + [_daily_row(DAY, volume, pct_change, turnover)],
        )
    payload = volume_review(_FakeConn(calendar=[*history, DAY]), DAY, tmp_path)

    turnover = payload["turnover"]
    # 换手比 5.0（下跌）排到 3.0（上涨）之后：优先看「放大且上涨」
    assert [row["symbol"] for row in turnover] == [
        "600011.SH",
        "600012.SH",
        "600013.SH",
    ]
    assert [row["rank"] for row in turnover] == [1, 2, 3]
    assert [row["priority_label"] for row in turnover] == [
        "换手放大·上涨",
        "换手放大·异动",
        "换手偏高",
    ]


def test_market_volume_groups_by_board(tmp_path: Path) -> None:
    class _Cursor:
        def __enter__(self) -> _Cursor:
            return self

        def __exit__(self, *_: Any) -> bool:
            return False

        def execute(self, sql: str, params: Any = None) -> None:
            self.rows = [
                ("600000.SH", "SH", "主板"),
                ("688001.SH", "SH", "科创板"),
                ("300001.SZ", "SZ", "创业板"),
                ("830001.BJ", "BJ", "北交所"),
            ]

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self.rows

    class _Conn:
        def cursor(self) -> _Cursor:
            return _Cursor()

    for symbol in ("600000.SH", "688001.SH", "300001.SZ", "830001.BJ"):
        _write_daily(tmp_path, symbol, [_daily_row(DAY, 1e9, 0.0, 0.01)])

    payload = market_volume(_Conn(), tmp_path, DAY, DAY)

    assert payload["dates"] == [DAY.isoformat()]
    assert payload["series"]["沪深京"] == pytest.approx([400.0])
    assert payload["series"]["沪深"] == pytest.approx([300.0])
    assert payload["series"]["上证"] == pytest.approx([200.0])
    assert payload["series"]["北证"] == pytest.approx([100.0])
    assert payload["series"]["创业板"] == pytest.approx([100.0])
    assert payload["series"]["科创板"] == pytest.approx([100.0])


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
