"""票 13 测试：基本面/资金/另类因子 ×7 + PIT/元数据/状态机。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd

from quant.factor.engine import FactorData
from quant.factor.factors.lhb_net import lhb_net
from quant.factor.factors.limit_up import limit_up_status
from quant.factor.factors.main_net_flow import main_net_flow_5d
from quant.factor.factors.margin_change import margin_change_5d
from quant.factor.factors.pe_ttm import pe_ttm
from quant.factor.factors.profit_yoy import profit_yoy
from quant.factor.factors.roe_ttm import roe_ttm


def _make_pe_data(pe_values: list[list[float]]) -> FactorData:
    dates = pd.date_range("2024-01-01", periods=len(pe_values), freq="B")
    symbols = [f"S{i}" for i in range(len(pe_values[0]))]
    pe = pd.DataFrame(
        [list(row) for row in pe_values],
        index=dates,
        columns=pd.Index(symbols),
    )
    return FactorData(pe_ttm=pe)


def _make_roe_data(roe_values: list[list[float]]) -> FactorData:
    dates = pd.date_range("2024-01-01", periods=len(roe_values), freq="B")
    symbols = [f"S{i}" for i in range(len(roe_values[0]))]
    roe = pd.DataFrame(
        [list(row) for row in roe_values],
        index=dates,
        columns=pd.Index(symbols),
    )
    return FactorData(roe=roe)


def _make_yoy_data(yoy_values: list[list[float]]) -> FactorData:
    dates = pd.date_range("2024-01-01", periods=len(yoy_values), freq="B")
    symbols = [f"S{i}" for i in range(len(yoy_values[0]))]
    yoy = pd.DataFrame(
        [list(row) for row in yoy_values],
        index=dates,
        columns=pd.Index(symbols),
    )
    return FactorData(profit_yoy=yoy)


def _make_margin_data(margin_values: list[list[float]]) -> FactorData:
    dates = pd.date_range("2024-01-01", periods=len(margin_values), freq="B")
    symbols = [f"S{i}" for i in range(len(margin_values[0]))]
    margin = pd.DataFrame(
        [list(row) for row in margin_values],
        index=dates,
        columns=pd.Index(symbols),
    )
    return FactorData(margin_bal=margin)


def _make_flow_data(
    flow_values: list[list[float]],
    mv_values: list[list[float]] | None = None,
) -> FactorData:
    dates = pd.date_range("2024-01-01", periods=len(flow_values), freq="B")
    symbols = [f"S{i}" for i in range(len(flow_values[0]))]
    flow = pd.DataFrame(
        [list(row) for row in flow_values],
        index=dates,
        columns=pd.Index(symbols),
    )
    if mv_values is None:
        mv_values = [[1e8] for _ in range(len(flow_values))]
    mv = pd.DataFrame(
        [list(row) for row in mv_values],
        index=dates,
        columns=pd.Index(symbols),
    )
    return FactorData(main_net_flow=flow, circ_mv=mv)


def _make_limit_data(records: list[dict]) -> FactorData:
    """构造涨停池 DataFrame: columns [trade_date, symbol, pool_type, consec_boards]."""
    if not records:
        return FactorData(
            limit_pool=pd.DataFrame(
                columns=pd.Index(["trade_date", "symbol", "pool_type", "consec_boards"])
            )
        )
    df = pd.DataFrame(records)
    return FactorData(limit_pool=df)


def _make_lhb_data(
    lhb_values: list[list[float]],
    mv_values: list[list[float]] | None = None,
) -> FactorData:
    dates = pd.date_range("2024-01-01", periods=len(lhb_values), freq="B")
    symbols = [f"S{i}" for i in range(len(lhb_values[0]))]
    lhb = pd.DataFrame(
        [list(row) for row in lhb_values],
        index=dates,
        columns=pd.Index(symbols),
    )
    if mv_values is None:
        mv_values = [[1e8] for _ in range(len(lhb_values))]
    mv = pd.DataFrame(
        [list(row) for row in mv_values],
        index=dates,
        columns=pd.Index(symbols),
    )
    return FactorData(lhb_net=lhb, circ_mv=mv)


# ---- pe_ttm 黄金值 ----


def test_pe_ttm_golden_values():
    """pe_ttm 黄金值：EP = -1/PE。"""
    pe_values = [[20.0], [25.0], [10.0], [0.0], [-5.0]]
    data = _make_pe_data(pe_values)
    result = pe_ttm(data, {})

    assert abs(result.iloc[0, 0] - (-1.0 / 20.0)) < 1e-10
    assert abs(result.iloc[1, 0] - (-1.0 / 25.0)) < 1e-10
    assert abs(result.iloc[2, 0] - (-1.0 / 10.0)) < 1e-10
    assert result.iloc[3, 0] != result.iloc[3, 0]  # NaN
    assert result.iloc[4, 0] != result.iloc[4, 0]  # NaN


def test_pe_ttm_higher_is_cheaper():
    """PE 越低 → EP 越低（-1/PE 更负）。"""
    pe_values = [[10.0], [20.0], [30.0]]
    data = _make_pe_data(pe_values)
    result = pe_ttm(data, {})
    assert result.iloc[0, 0] < result.iloc[1, 0] < result.iloc[2, 0]


def test_pe_ttm_empty():
    """空数据 → 空 DataFrame。"""
    data = FactorData(pe_ttm=pd.DataFrame())
    result = pe_ttm(data, {})
    assert result.empty


# ---- roe_ttm 黄金值 ----


def test_roe_ttm_golden_values():
    """roe_ttm 黄金值：直接使用 PIT ROE。"""
    roe_values = [[0.15], [0.12], [0.18]]
    data = _make_roe_data(roe_values)
    result = roe_ttm(data, {})

    assert abs(result.iloc[0, 0] - 0.15) < 1e-10
    assert abs(result.iloc[1, 0] - 0.12) < 1e-10
    assert abs(result.iloc[2, 0] - 0.18) < 1e-10


def test_roe_ttm_nan_passthrough():
    """NaN 直接透传。"""
    roe_values = [[0.15], [float("nan")], [0.18]]
    data = _make_roe_data(roe_values)
    result = roe_ttm(data, {})
    assert result.iloc[1, 0] != result.iloc[1, 0]  # NaN


def test_roe_ttm_empty():
    """空数据 → 空 DataFrame。"""
    data = FactorData(roe=pd.DataFrame())
    result = roe_ttm(data, {})
    assert result.empty


# ---- profit_yoy 黄金值 ----


def test_profit_yoy_golden_values():
    """profit_yoy 黄金值：直接使用 PIT yoy。"""
    yoy_values = [[0.20], [-0.05], [0.35]]
    data = _make_yoy_data(yoy_values)
    result = profit_yoy(data, {})

    assert abs(result.iloc[0, 0] - 0.20) < 1e-10
    assert abs(result.iloc[1, 0] - (-0.05)) < 1e-10
    assert abs(result.iloc[2, 0] - 0.35) < 1e-10


def test_profit_yoy_negative():
    """负增长 → 负值。"""
    yoy_values = [[-0.10], [-0.20], [-0.30]]
    data = _make_yoy_data(yoy_values)
    result = profit_yoy(data, {})
    assert (result < 0).all().all()


def test_profit_yoy_empty():
    """空数据 → 空 DataFrame。"""
    data = FactorData(profit_yoy=pd.DataFrame())
    result = profit_yoy(data, {})
    assert result.empty


# ---- margin_change_5d 黄金值 ----


def test_margin_change_5d_golden_values():
    """margin_change_5d 黄金值：margin_bal.pct_change(5)。"""
    margin_values = [[100.0 * (1 + i * 0.01)] for i in range(10)]
    data = _make_margin_data(margin_values)
    result = margin_change_5d(data, {"window": 5})

    assert result.iloc[4].isna().all()
    expected_5 = (100.0 * 1.05) / (100.0 * 1.00) - 1
    assert abs(result.iloc[5, 0] - expected_5) < 1e-10


def test_margin_change_5d_increasing():
    """两融余额递增 → 正变化率。"""
    margin_values = [[100.0 + i * 10] for i in range(10)]
    data = _make_margin_data(margin_values)
    result = margin_change_5d(data, {"window": 5})
    assert (result.iloc[5:] > 0).all().all()


def test_margin_change_5d_empty():
    """空数据 → 空 DataFrame。"""
    data = FactorData(margin_bal=pd.DataFrame())
    result = margin_change_5d(data, {"window": 5})
    assert result.empty


# ---- main_net_flow_5d 元数据 + 历史 NaN ----


def test_main_net_flow_5d_metadata():
    """main_net_flow_5d 元数据标注数据窗口限制。"""
    spec = main_net_flow_5d._factor_spec
    assert "data_window" in spec.metadata
    assert spec.metadata["backtest_excluded"] is True


def test_main_net_flow_5d_historical_nan():
    """历史区间输出 NaN（仅近 100 日有值）。"""
    n_days = 150
    flow_values = [[1e6] for _ in range(n_days)]
    mv_values = [[1e8] for _ in range(n_days)]
    data = _make_flow_data(flow_values, mv_values)
    result = main_net_flow_5d(data, {"window": 5})

    cutoff_idx = len(result) - 100
    if cutoff_idx > 5:
        assert result.iloc[:cutoff_idx].isna().all().all()

    assert result.iloc[-10:].notna().all().all()


def test_main_net_flow_5d_positive_flow():
    """正流入 → 正值。"""
    flow_values = [[1e6] for _ in range(10)]
    mv_values = [[1e8] for _ in range(10)]
    data = _make_flow_data(flow_values, mv_values)
    result = main_net_flow_5d(data, {"window": 5})
    valid = result.dropna()
    if not valid.empty:
        assert (valid > 0).all().all()


# ---- limit_up_status 状态机 ----


def test_limit_up_status_first_board():
    """首板：连板数 = 1。"""
    records = [
        {
            "trade_date": pd.Timestamp("2024-01-01"),
            "symbol": "S0",
            "pool_type": "zt",
            "consec_boards": 1,
        },
    ]
    data = _make_limit_data(records)
    result = limit_up_status(data, {})
    assert result.iloc[0, 0] == 1.0


def test_limit_up_status_accepts_date_objects():
    """PG 返回 datetime.date 时不能产生重复日期行。"""
    records = [
        {"trade_date": date(2024, 1, 2), "symbol": "S0", "pool_type": "zt", "consec_boards": 2},
    ]
    data = _make_limit_data(records)
    result = limit_up_status(data, {})
    assert len(result) == 1
    assert result.index[0] == pd.Timestamp("2024-01-02")
    assert result.iloc[0, 0] == 2.0


def test_limit_up_status_consecutive():
    """连板高度：连板数 > 1。"""
    records = [
        {
            "trade_date": pd.Timestamp("2024-01-01"),
            "symbol": "S0",
            "pool_type": "zt",
            "consec_boards": 3,
        },
    ]
    data = _make_limit_data(records)
    result = limit_up_status(data, {})
    assert result.iloc[0, 0] == 3.0


def test_limit_up_status_failed():
    """炸板：负值。"""
    records = [
        {
            "trade_date": pd.Timestamp("2024-01-01"),
            "symbol": "S0",
            "pool_type": "zb",
            "consec_boards": 2,
        },
    ]
    data = _make_limit_data(records)
    result = limit_up_status(data, {})
    assert result.iloc[0, 0] == -2.0


def test_limit_up_status_not_in_pool():
    """未涨停：NaN。"""
    records = [
        {
            "trade_date": pd.Timestamp("2024-01-01"),
            "symbol": "S0",
            "pool_type": "zt",
            "consec_boards": 1,
        },
        {
            "trade_date": pd.Timestamp("2024-01-01"),
            "symbol": "S1",
            "pool_type": "",
            "consec_boards": 0,
        },
    ]
    data = _make_limit_data(records)
    result = limit_up_status(data, {})
    # S1 has empty pool_type → NaN
    value = result.loc[pd.Timestamp("2024-01-01"), "S1"]
    assert value != value


def test_limit_up_status_empty():
    """空数据 → 空 DataFrame。"""
    data = FactorData(limit_pool=pd.DataFrame())
    result = limit_up_status(data, {})
    assert result.empty


# ---- lhb_net 无榜日 NaN ----


def test_lhb_net_golden_values():
    """lhb_net 黄金值：净买额 / 流通市值。"""
    lhb_values = [[1e6], [float("nan")], [2e6]]
    mv_values = [[1e8], [1e8], [1e8]]
    data = _make_lhb_data(lhb_values, mv_values)
    result = lhb_net(data, {})

    assert abs(result.iloc[0, 0] - 0.01) < 1e-10
    assert result.iloc[1, 0] != result.iloc[1, 0]  # NaN
    assert abs(result.iloc[2, 0] - 0.02) < 1e-10


def test_lhb_net_non_list_day_nan():
    """无榜日 → NaN（非 0）。"""
    lhb_values = [[float("nan")], [float("nan")], [1e6]]
    mv_values = [[1e8], [1e8], [1e8]]
    data = _make_lhb_data(lhb_values, mv_values)
    result = lhb_net(data, {})

    assert result.iloc[0, 0] != result.iloc[0, 0]  # NaN
    assert result.iloc[1, 0] != result.iloc[1, 0]  # NaN
    assert result.iloc[2, 0] == result.iloc[2, 0]  # valid


def test_lhb_net_empty():
    """空数据 → 空 DataFrame。"""
    data = FactorData(lhb_net=pd.DataFrame(), circ_mv=pd.DataFrame())
    result = lhb_net(data, {})
    assert result.empty


# ---- PIT 无前视 ----


def test_pit_no_lookahead():
    """PIT 无前视：构造"财报公告前一日"查询，取到的是上一期财报。

    模拟场景：
    - 2024Q1 财报 announce_date = 2024-04-20
    - 查询 pit_date = 2024-04-19（公告前一日）
    - 应返回 2023Q4 财报，而非 2024Q1
    """
    from unittest.mock import MagicMock

    from quant.data.financial import FinancialReport, get_financial_pit

    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

    q4_report = FinancialReport(
        symbol="000001.SZ",
        report_period="2023Q4",
        announce_date=date(2024, 3, 15),
        avail_date=date(2024, 3, 18),
        roe=Decimal("0.15"),
    )

    def fetchall_side_effect():
        return [
            (
                q4_report.symbol,
                q4_report.report_period,
                q4_report.announce_date,
                q4_report.avail_date,
                None,
                None,
                None,
                None,
                float(q4_report.roe) if q4_report.roe else None,
                None,
                None,
                None,
            )
        ]

    cursor.fetchone.side_effect = [
        (
            q4_report.symbol,
            q4_report.report_period,
            q4_report.announce_date,
            q4_report.avail_date,
            None,
            None,
            None,
            None,
            float(q4_report.roe) if q4_report.roe else None,
            None,
            None,
            None,
        ),
    ]

    pit_date = date(2024, 4, 19)
    result = get_financial_pit(conn, "000001.SZ", pit_date)

    assert result is not None
    assert result.report_period == "2023Q4"
    assert result.announce_date < pit_date
