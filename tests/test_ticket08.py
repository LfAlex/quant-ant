"""票 08 测试：退市/两融/龙虎榜/涨停池/状态宽表/SSE 字段陷阱。"""

from __future__ import annotations

import json
from datetime import date, time
from unittest.mock import MagicMock

import pandas as pd
import pytest

from quant.data.bazi import compute_bazi
from quant.data.delisting import (
    DelistingRecord,
    _parse_sh_delist,
    _parse_sz_delist,
    get_delisted_symbols,
    load_delisting,
    store_delisting,
    validate_delist_daily_continuity,
)
from quant.data.limit_pool import (
    LimitPoolRecord,
    fetch_limit_pool,
    get_limit_pool,
    store_limit_pool,
)
from quant.data.margin import (
    MARGIN_START,
    MarginDetail,
    get_margin,
    store_margin,
)
from quant.data.status import (
    StockStatus,
    extract_status_from_daily,
    get_status,
    get_status_range,
    is_tradeable,
    store_status,
)
from quant.data.top_traders import (
    TopTraderRecord,
    fetch_seat_records,
    fetch_top_traders,
    fetch_top_traders_range,
    get_top_traders,
    store_top_traders,
)


def _mock_conn_with_cursor():
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


# ---- 退市模块 ----


def test_sh_delist_field_trap():
    """上交所字段陷阱：「暂停上市日期」对 STATE_CODE=3 实为退市日期。"""
    df = pd.DataFrame(
        {
            "公司代码": ["600001", "600002", "600003"],
            "STATE_CODE": ["3", "3", "1"],
            "暂停上市日期": ["2020-06-15", "2021-03-01", "2022-01-01"],
            "暂停上市价": [3.50, 2.10, 5.00],
        }
    )

    records = _parse_sh_delist(df)

    assert len(records) == 2  # STATE_CODE=3 才处理
    assert records[0].symbol == "600001.SH"
    assert records[0].delist_date == date(2020, 6, 15)
    assert records[0].last_price == 3.50
    assert records[1].symbol == "600002.SH"
    assert records[1].delist_date == date(2021, 3, 1)


def test_sh_delist_skips_non_state3():
    """STATE_CODE!=3 的记录应被忽略。"""
    df = pd.DataFrame(
        {
            "公司代码": ["600010"],
            "STATE_CODE": ["1"],
            "暂停上市日期": ["2020-01-01"],
            "暂停上市价": [1.00],
        }
    )
    records = _parse_sh_delist(df)
    assert len(records) == 0


def test_store_and_load_delisting():
    """退市信息入库 + 查询。"""
    conn, cursor = _mock_conn_with_cursor()

    records = [
        DelistingRecord(
            symbol="600001.SH",
            delist_date=date(2020, 6, 15),
            last_price=3.50,
            is_rehab=False,
            name="邯郸钢铁",
            list_date=date(1998, 1, 22),
        ),
        DelistingRecord(
            symbol="000002.SZ",
            delist_date=date(2021, 3, 1),
            last_price=2.10,
            is_rehab=False,
            name="万科A",
            list_date=date(1991, 1, 29),
        ),
    ]

    # stock 维度补档（ON CONFLICT DO NOTHING，已建档的标的不会被覆盖）
    store_delisting(conn, records)
    # 第 1 次：补 stock 维度；第 2 次：写 delisting_info
    assert cursor.executemany.call_count == 2
    stock_sql = cursor.executemany.call_args_list[0].args[0]
    assert "INSERT INTO stock" in stock_sql
    assert "DO NOTHING" in stock_sql

    def _stock_row(symbol, name, exchange, board, list_date):
        bazi = compute_bazi(list_date)
        return (
            symbol,
            name,
            exchange,
            board,
            list_date,
            bazi["lunar_date"],
            json.dumps(bazi, ensure_ascii=False),
        )

    assert cursor.executemany.call_args_list[0].args[1] == [
        _stock_row("600001.SH", "邯郸钢铁", "SH", "主板", date(1998, 1, 22)),
        _stock_row("000002.SZ", "万科A", "SZ", "主板", date(1991, 1, 29)),
    ]

    cursor.fetchall.return_value = [
        ("600001.SH", date(2020, 6, 15), 3.50, False),
        ("000002.SZ", date(2021, 3, 1), 2.10, False),
    ]

    loaded = load_delisting(conn)
    assert len(loaded) == 2
    assert loaded[0].symbol == "600001.SH"
    assert loaded[0].delist_date == date(2020, 6, 15)


def test_store_delisting_skips_unregistered_symbol():
    """无法建档（缺上市日期且 stock 无此标的）的退市记录跳过，不再撞外键。"""
    conn, cursor = _mock_conn_with_cursor()
    cursor.fetchall.return_value = []

    records = [
        DelistingRecord(
            symbol="900001.SH",
            delist_date=date(2020, 6, 15),
            list_date=None,
        )
    ]

    assert store_delisting(conn, records) == 0
    cursor.executemany.assert_not_called()


def test_parse_delist_carries_name_and_list_date():
    """退市列表带「公司简称/上市日期」，用于 stock 维度补档。"""
    sh = pd.DataFrame(
        {
            "公司代码": ["600001"],
            "公司简称": ["邯郸钢铁"],
            "上市日期": ["1998-01-22"],
            "暂停上市日期": ["2009-12-29"],
        }
    )
    records = _parse_sh_delist(sh)
    assert len(records) == 1  # 现版本 akshare payload 无 STATE_CODE 列
    assert records[0].name == "邯郸钢铁"
    assert records[0].list_date == date(1998, 1, 22)

    sz = pd.DataFrame(
        {
            "证券代码": ["000003"],
            "证券简称": ["PT金田Ａ"],
            "上市日期": [""],
            "终止上市日期": ["2002-06-14"],
        }
    )
    sz_records = _parse_sz_delist(sz)
    assert len(sz_records) == 1
    assert sz_records[0].list_date is None
    assert sz_records[0].name == "PT金田Ａ"


def test_get_delisted_symbols():
    """返回 {symbol: delist_date} 映射。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchall.return_value = [
        ("600001.SH", date(2020, 6, 15), 3.50, False),
        ("000002.SZ", date(2021, 3, 1), 2.10, False),
    ]

    result = get_delisted_symbols(conn)
    assert result == {
        "600001.SH": date(2020, 6, 15),
        "000002.SZ": date(2021, 3, 1),
    }


def test_delist_daily_continuity():
    """退市股日线连续性验证：最后交易日应在 delist_date 附近。"""
    daily_df = pd.DataFrame(
        {
            "date": [date(2020, 6, 10), date(2020, 6, 11), date(2020, 6, 12)],
            "close": [3.80, 3.60, 3.50],
        }
    )

    assert validate_delist_daily_continuity(daily_df, date(2020, 6, 15)) is True
    assert validate_delist_daily_continuity(daily_df, date(2020, 7, 1)) is False
    assert validate_delist_daily_continuity(pd.DataFrame(), date(2020, 6, 15)) is False


# ---- 两融模块 ----


def test_margin_start_date():
    """两融数据起始日期不晚于 2010-03。"""
    assert date(2010, 3, 31) >= MARGIN_START


def test_store_and_get_margin():
    """两融明细入库 + 查询。"""
    conn, cursor = _mock_conn_with_cursor()

    records = [
        MarginDetail(
            trade_date=date(2024, 10, 8),
            symbol="600519.SH",
            margin_buy=1000000.0,
            margin_repay=500000.0,
            margin_bal=50000000.0,
            short_sell=10000.0,
            short_repay=5000.0,
            short_bal=200000.0,
            source="akshare",
        ),
    ]

    store_margin(conn, records)
    cursor.executemany.assert_called_once()

    cursor.fetchall.return_value = [
        (
            date(2024, 10, 8),
            "600519.SH",
            1000000.0,
            500000.0,
            50000000.0,
            10000.0,
            5000.0,
            200000.0,
            "akshare",
        ),
    ]

    result = get_margin(conn, "600519.SH", date(2024, 10, 1), date(2024, 10, 31))
    assert len(result) == 1
    assert result.iloc[0]["margin_bal"] == 50000000.0


def test_margin_empty_result():
    """查询无数据时返回空 DataFrame。"""
    conn, cursor = _mock_conn_with_cursor()
    cursor.fetchall.return_value = []

    result = get_margin(conn, "600519.SH", date(2024, 1, 1), date(2024, 1, 31))
    assert result.empty
    assert "margin_bal" in result.columns


# ---- 龙虎榜模块 ----


def test_top_traders_has_seat_and_net_buy():
    """龙虎榜含席位与净买额字段。"""
    conn, cursor = _mock_conn_with_cursor()

    records = [
        TopTraderRecord(
            trade_date=date(2024, 10, 8),
            symbol="600519.SH",
            reason="日涨幅偏离值达7%",
            seat_name="中信证券北京总部",
            buy_amount=5000000.0,
            sell_amount=1000000.0,
            net_amount=4000000.0,
            source="akshare",
        ),
    ]

    store_top_traders(conn, records)
    cursor.executemany.assert_called_once()

    cursor.fetchall.return_value = [
        (
            date(2024, 10, 8),
            "600519.SH",
            "日涨幅偏离值达7%",
            "中信证券北京总部",
            5000000.0,
            1000000.0,
            4000000.0,
            "akshare",
        ),
    ]

    result = get_top_traders(conn, "600519.SH", date(2024, 10, 1), date(2024, 10, 31))
    assert len(result) == 1
    assert result.iloc[0]["seat_name"] == "中信证券北京总部"
    assert result.iloc[0]["net_amount"] == 4000000.0


def test_top_traders_start_from_2015():
    """龙虎榜数据起始日期为 2015。"""
    from quant.data.top_traders import LHB_START

    assert date(2015, 1, 1) == LHB_START


def test_fetch_top_traders_range_uses_row_day(monkeypatch):
    """区间接口一次返回多日：trade_date 取「上榜日」，不是请求区间起点。"""
    frame = pd.DataFrame(
        {
            "代码": ["600519", "000001", "430047", "300750"],
            "上榜日": ["2025-09-01", "2025-09-02", "2025-09-02", None],
            "上榜原因": ["机构买入", "日涨幅偏离", "北交所", "游资"],
            "龙虎榜买入额": [1e8, 2e8, 3e8, 4e8],
            "龙虎榜卖出额": [0.5e8, 0.6e8, 0.7e8, 0.8e8],
            "龙虎榜净买额": [5e7, 1.4e8, 2.3e8, 3.2e8],
        }
    )
    monkeypatch.setattr("quant.data.top_traders.ak.stock_lhb_detail_em", lambda **kwargs: frame)

    records = fetch_top_traders_range(date(2025, 9, 1), date(2025, 9, 30))

    assert [(r.symbol, r.trade_date, r.seat_name) for r in records] == [
        ("600519.SH", date(2025, 9, 1), ""),
        ("000001.SZ", date(2025, 9, 2), ""),
        ("430047.BJ", date(2025, 9, 2), ""),
    ]
    assert records[1].net_amount == 1.4e8
    assert records[1].reason == "日涨幅偏离"
    assert records[2].net_amount == 2.3e8


def test_fetch_seat_records_keeps_bj_symbol_and_separates_errors(monkeypatch):
    frame = pd.DataFrame(
        {
            "交易营业部名称": ["机构专用", "机构专用", "拉萨天团"],
            "买入金额": [1e7, 5e6, 0.0],
            "卖出金额": [0.0, 0.0, 8e6],
            "净额": [1e7, 5e6, -8e6],
            "类型": ["日涨幅偏离", "日涨幅偏离", "日涨幅偏离"],
        }
    )

    from quant.data.ingestion.base import SourceBanned

    def fake_detail(*, symbol, date, flag):
        if flag == "卖出":
            raise SourceBanned("boom")
        return frame

    monkeypatch.setattr("quant.data.top_traders.ak.stock_lhb_stock_detail_em", fake_detail)

    result = fetch_seat_records("920067.BJ", date(2026, 11, 27), "日涨幅偏离")

    assert {r.symbol for r in result.records} == {"920067.BJ"}
    seats = {r.seat_name: r for r in result.records}
    # 同一席位在两行里重复出现时保留成交额最大的那行，不求和
    assert seats["机构专用"].buy_amount == pytest.approx(1e7)
    assert seats["拉萨天团"].sell_amount == pytest.approx(8e6)
    assert len(result.errors) == 1 and "卖出" in result.errors[0]


def test_fetch_seat_records_deduplicates_identical_buy_and_sell_rows(monkeypatch):
    """东财买卖两榜对同一席位返回同一条全日统计，合并时不能相加。"""
    frame = pd.DataFrame(
        {
            "交易营业部名称": ["深股通专用", "机构专用"],
            "买入金额": [1.2e9, 2e8],
            "卖出金额": [7e8, 5e8],
            "净额": [5e8, -3e8],
            "类型": ["日涨幅达到15%的前5只证券", "日涨幅达到15%的前5只证券"],
        }
    )
    monkeypatch.setattr(
        "quant.data.top_traders.ak.stock_lhb_stock_detail_em",
        lambda **kwargs: frame,
    )

    result = fetch_seat_records("300502.SZ", date(2026, 11, 27))

    seats = {r.seat_name: r for r in result.records}
    assert seats["深股通专用"].buy_amount == pytest.approx(1.2e9)
    assert seats["深股通专用"].sell_amount == pytest.approx(7e8)
    assert len(result.records) == 2


def test_fetch_seat_records_treats_none_frames_as_no_seats(monkeypatch):
    monkeypatch.setattr(
        "quant.data.top_traders.ak.stock_lhb_stock_detail_em",
        lambda **kwargs: None,
    )
    result = fetch_seat_records("600519.SH", date(2026, 11, 27))
    assert result.records == [] and result.errors == []


def test_fetch_seat_records_keeps_same_seat_across_reasons(monkeypatch):
    """同日多张榜的同名席位金额不同，必须按上榜原因分别保留。"""
    frame = pd.DataFrame(
        {
            "交易营业部名称": ["国信证券浙江互联网分公司", "国信证券浙江互联网分公司"],
            "买入金额": [4.3e7, 8.6e7],
            "卖出金额": [4.2e7, 6.9e7],
            "净额": [1e6, 1.7e7],
            "类型": [
                "日换手率达到20%的前5只证券",
                "连续三个交易日内，跌幅偏离值累计达到20%的证券",
            ],
        }
    )
    monkeypatch.setattr(
        "quant.data.top_traders.ak.stock_lhb_stock_detail_em",
        lambda **kwargs: frame,
    )

    result = fetch_seat_records("002685.SZ", date(2026, 11, 27))

    boards = {record.reason: record for record in result.records}
    assert len(result.records) == 2
    assert boards["日换手率达到20%的前5只证券"].buy_amount == pytest.approx(4.3e7)
    assert boards["连续三个交易日内，跌幅偏离值累计达到20%的证券"].buy_amount == pytest.approx(
        8.6e7
    )


def test_fetch_top_traders_keeps_each_board_and_fetches_seats_once(monkeypatch):
    """同日多张榜：汇总行各存一条，席位接口逐股只抓一次。"""
    from quant.data.ingestion.base import RateLimiter

    detail = pd.DataFrame(
        {
            "代码": ["002685", "002685"],
            "上榜原因": [
                "日换手率达到20%的前5只证券",
                "连续三个交易日内，跌幅偏离值累计达到20%的证券",
            ],
            "龙虎榜买入额": [2e8, 4e8],
            "龙虎榜卖出额": [2.4e8, 5.3e8],
            "龙虎榜净买额": [-4e7, -1.3e8],
        }
    )
    seats = pd.DataFrame(
        {
            "交易营业部名称": ["国信证券浙江互联网分公司"],
            "买入金额": [8.6e7],
            "卖出金额": [6.9e7],
            "净额": [1.7e7],
            "类型": ["连续三个交易日内，跌幅偏离值累计达到20%的证券"],
        }
    )
    calls: list[tuple[str, str]] = []

    def fake_seat(*, symbol, date, flag):
        calls.append((symbol, flag))
        return seats

    monkeypatch.setattr("quant.data.top_traders.ak.stock_lhb_detail_em", lambda **kwargs: detail)
    monkeypatch.setattr("quant.data.top_traders.ak.stock_lhb_stock_detail_em", fake_seat)

    records = fetch_top_traders(date(2026, 11, 27), RateLimiter(0.0))

    summaries = [record for record in records if not record.seat_name]
    assert {(record.reason, record.net_amount) for record in summaries} == {
        ("日换手率达到20%的前5只证券", -4e7),
        ("连续三个交易日内，跌幅偏离值累计达到20%的证券", -1.3e8),
    }
    assert len(calls) == 2  # 买入 + 卖出各一次，不因两张榜重复抓取
    assert any(record.seat_name for record in records)


# ---- 涨停池/炸板池模块 ----


def test_limit_pool_fields_complete():
    """涨停池/炸板池字段完整：首板/连板高度、封单率、炸板次数。"""
    conn, cursor = _mock_conn_with_cursor()

    records = [
        LimitPoolRecord(
            trade_date=date(2024, 10, 8),
            symbol="600519.SH",
            pool_type="zt",
            first_time=time(9, 30, 0),
            last_time=time(14, 55, 0),
            open_count=2,
            seal_amount=100000000.0,
            seal_rate=0.05,
            consec_boards=3,
            turnover_rate=0.08,
            amount=500000000.0,
            circ_mv=2000000000.0,
            source="akshare",
        ),
        LimitPoolRecord(
            trade_date=date(2024, 10, 8),
            symbol="000001.SZ",
            pool_type="zb",
            first_time=time(9, 45, 0),
            last_time=time(10, 30, 0),
            open_count=5,
            seal_amount=50000000.0,
            seal_rate=0.02,
            consec_boards=1,
            turnover_rate=0.12,
            amount=300000000.0,
            circ_mv=1500000000.0,
            source="akshare",
        ),
    ]

    store_limit_pool(conn, records)
    cursor.executemany.assert_called_once()

    cursor.fetchall.return_value = [
        (
            date(2024, 10, 8),
            "600519.SH",
            "zt",
            time(9, 30, 0),
            time(14, 55, 0),
            2,
            100000000.0,
            0.05,
            3,
            0.08,
            500000000.0,
            2000000000.0,
            "akshare",
        ),
    ]

    result = get_limit_pool(conn, date(2024, 10, 8), pool_type="zt")
    assert len(result) == 1
    assert result.iloc[0]["consec_boards"] == 3
    assert result.iloc[0]["seal_rate"] == 0.05
    assert result.iloc[0]["open_count"] == 2


def test_limit_pool_zb_type():
    """炸板池类型查询。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchall.return_value = [
        (
            date(2024, 10, 8),
            "000001.SZ",
            "zb",
            time(9, 45, 0),
            time(10, 30, 0),
            5,
            50000000.0,
            0.02,
            1,
            0.12,
            300000000.0,
            1500000000.0,
            "akshare",
        ),
    ]

    result = get_limit_pool(conn, date(2024, 10, 8), pool_type="zb")
    assert len(result) == 1
    assert result.iloc[0]["pool_type"] == "zb"
    assert result.iloc[0]["open_count"] == 5


def test_fetch_limit_pool_parses_eastmoney_columns(monkeypatch):
    """列名钉死：东财实际给「封板资金/炸板次数/首次封板时间」，
    历史代码按「封单金额/开板次数」取值致这两列全为 NULL。
    """
    zt = pd.DataFrame(
        [
            {
                "代码": "600519",
                "首次封板时间": "092502",
                "最后封板时间": "130000",
                "炸板次数": 3,
                "封板资金": 242852202,
                "连板数": 2,
                "换手率": 0.08,
                "成交额": 5.0e8,
                "流通市值": 2.0e9,
            }
        ]
    )
    zb = pd.DataFrame(
        [
            {
                "代码": "000001",
                "首次封板时间": 93016,
                "炸板次数": 2,
                "换手率": 0.12,
                "成交额": 3.0e8,
                "流通市值": 1.5e9,
            }
        ]
    )
    monkeypatch.setattr("quant.data.limit_pool.ak.stock_zt_pool_em", lambda date=None: zt)
    monkeypatch.setattr("quant.data.limit_pool.ak.stock_zt_pool_zbgc_em", lambda date=None: zb)

    records = fetch_limit_pool(date(2026, 10, 30))
    by_type = {r.pool_type: r for r in records}

    zt_rec = by_type["zt"]
    assert zt_rec.symbol == "600519.SH"
    assert zt_rec.seal_amount == 242852202.0
    assert zt_rec.first_time == time(9, 25, 2)
    assert zt_rec.last_time == time(13, 0, 0)
    assert zt_rec.open_count == 3
    assert zt_rec.consec_boards == 2
    # 东财这两个池都不提供封单率，缺失即 NULL，不猜值
    assert zt_rec.seal_rate is None

    zb_rec = by_type["zb"]
    assert zb_rec.symbol == "000001.SZ"
    assert zb_rec.first_time == time(9, 30, 16)
    assert zb_rec.open_count == 2
    assert zb_rec.seal_amount is None
    assert zb_rec.consec_boards == 1


# ---- 状态宽表 ----


def test_extract_status_from_daily():
    """从日线数据提取 tradestatus/isST 状态。"""
    daily_df = pd.DataFrame(
        {
            "date": [date(2024, 10, 8), date(2024, 10, 9)],
            "close": [100.0, 102.0],
            "tradestatus": [1, 1],
            "isST": [0, 0],
        }
    )

    records = extract_status_from_daily(daily_df, "600519.SH")
    assert len(records) == 2
    assert records[0].tradestatus == 1
    assert records[0].is_st == 0


def test_store_and_get_status():
    """状态宽表入库 + 查询任意 symbol×date。"""
    conn, cursor = _mock_conn_with_cursor()

    records = [
        StockStatus(
            symbol="600519.SH",
            trade_date=date(2024, 10, 8),
            tradestatus=1,
            is_st=0,
            source="baostock",
        ),
        StockStatus(
            symbol="600519.SH",
            trade_date=date(2024, 10, 9),
            tradestatus=0,  # 停牌
            is_st=0,
            source="baostock",
        ),
    ]

    store_status(conn, records)
    cursor.executemany.assert_called_once()

    cursor.fetchone.return_value = (
        "600519.SH",
        date(2024, 10, 8),
        1,
        0,
        "baostock",
    )

    result = get_status(conn, "600519.SH", date(2024, 10, 8))
    assert result is not None
    assert result.tradestatus == 1
    assert result.is_st == 0


def test_is_tradeable():
    """判断 symbol×date 是否可交易。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchone.return_value = (
        "600519.SH",
        date(2024, 10, 8),
        1,
        0,
        "baostock",
    )
    assert is_tradeable(conn, "600519.SH", date(2024, 10, 8)) is True

    cursor.fetchone.return_value = (
        "600519.SH",
        date(2024, 10, 9),
        0,
        0,
        "baostock",
    )
    assert is_tradeable(conn, "600519.SH", date(2024, 10, 9)) is False

    cursor.fetchone.return_value = None
    assert is_tradeable(conn, "600519.SH", date(2024, 1, 1)) is False


def test_get_status_range():
    """查询区间状态。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchall.return_value = [
        ("600519.SH", date(2024, 10, 8), 1, 0, "baostock"),
        ("600519.SH", date(2024, 10, 9), 1, 1, "baostock"),  # ST
    ]

    result = get_status_range(conn, "600519.SH", date(2024, 10, 1), date(2024, 10, 31))
    assert len(result) == 2
    assert result.iloc[1]["is_st"] == 1


def test_status_empty_result():
    """查询无数据时返回空 DataFrame。"""
    conn, cursor = _mock_conn_with_cursor()
    cursor.fetchall.return_value = []

    result = get_status_range(conn, "600519.SH", date(2024, 1, 1), date(2024, 1, 31))
    assert result.empty
    assert "tradestatus" in result.columns
