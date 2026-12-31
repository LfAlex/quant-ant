"""票 05 测试：复权引擎、事件入库、交叉校验、修正检测。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from quant.data.adjust import (
    AdjustmentEngine,
    CorporateEvent,
    calculate_adjustment_factor,
)
from quant.data.qfq_validation import (
    compare_qfq_series,
    local_qfq_series,
    reference_qfq_series,
    resolve_window,
    to_close_series,
)
from quant.data.store import store_daily


def test_cash_div_factor():
    """现金分红调整系数：factor = 1 - cash / close。"""
    event = CorporateEvent(
        symbol="600519.SH",
        ex_date=date(2024, 6, 28),
        event_type="cash_div",
        cash_per_share=Decimal("10.0"),
    )
    close = Decimal("100.0")
    factor = calculate_adjustment_factor(event, close)
    assert factor == Decimal("0.9")  # 1 - 10/100


def test_share_div_factor():
    """送股调整系数：factor = 1 / (1 + ratio)。"""
    event = CorporateEvent(
        symbol="600519.SH",
        ex_date=date(2024, 6, 28),
        event_type="share_div",
        share_ratio=Decimal("0.5"),  # 10 送 5
    )
    close = Decimal("100.0")
    factor = calculate_adjustment_factor(event, close)
    assert factor == Decimal("1") / Decimal("1.5")


def test_transfer_factor():
    """转增调整系数：同送股。"""
    event = CorporateEvent(
        symbol="600519.SH",
        ex_date=date(2024, 6, 28),
        event_type="transfer",
        share_ratio=Decimal("0.3"),  # 10 转 3
    )
    close = Decimal("100.0")
    factor = calculate_adjustment_factor(event, close)
    assert factor == Decimal("1") / Decimal("1.3")


def _raw_prices(rows: list[tuple]) -> pd.DataFrame:
    """构造原始价 DataFrame。"""
    return pd.DataFrame(
        rows,
        columns=pd.Index(["date", "open", "high", "low", "close"]),
    )


def test_same_day_share_and_transfer_sum_ratios():
    """同日送股+转增合并股数（10送8转12 应为 1/3，而非 1/1.8 × 1/2.2）。"""
    events = [
        CorporateEvent(
            symbol="002594.SZ",
            ex_date=date(2025, 7, 29),
            event_type="share_div",
            share_ratio=Decimal("0.8"),
        ),
        CorporateEvent(
            symbol="002594.SZ",
            ex_date=date(2025, 7, 29),
            event_type="transfer",
            share_ratio=Decimal("1.2"),
        ),
    ]
    raw = _raw_prices(
        [
            (date(2025, 7, 28), 120.0, 120.0, 120.0, 120.0),
            (date(2025, 7, 29), 40.0, 40.0, 40.0, 40.0),
        ]
    )
    result = AdjustmentEngine(events, allow_qfq=True).calculate_qfq("002594.SZ", raw)
    assert result["qfq_close"].iloc[0] == pytest.approx(40.0)
    assert result["qfq_close"].iloc[1] == pytest.approx(40.0)


def test_qfq_calculates_all_columns():
    """qfq 计算输出包含所有必需列。"""
    raw = _raw_prices(
        [
            (date(2024, 10, 8), 100.0, 105.0, 99.0, 103.0),
        ]
    )
    engine = AdjustmentEngine([], allow_qfq=True)
    result = engine.calculate_qfq("000001.SZ", raw)

    assert "qfq_close" in result.columns
    assert "qfq_open" in result.columns
    assert "qfq_high" in result.columns
    assert "qfq_low" in result.columns


def test_qfq_no_events():
    """无事件时 qfq = raw。"""
    raw = _raw_prices(
        [
            (date(2024, 10, 8), 100.0, 105.0, 99.0, 103.0),
            (date(2024, 10, 9), 103.0, 108.0, 102.0, 106.0),
        ]
    )
    engine = AdjustmentEngine([], allow_qfq=True)
    result = engine.calculate_qfq("000001.SZ", raw)

    assert len(result) == 2
    assert result.loc[0, "qfq_close"] == 103.0
    assert result.loc[1, "qfq_close"] == 106.0


def test_qfq_with_cash_div():
    """现金分红后 qfq 调整（以最新日为基准）。"""
    raw = _raw_prices(
        [
            (date(2024, 10, 7), 100.0, 105.0, 99.0, 100.0),  # 除权日前
            (date(2024, 10, 8), 90.0, 95.0, 89.0, 90.0),  # 除权日（分红 10 元）
        ]
    )
    events = [
        CorporateEvent(
            symbol="600519.SH",
            ex_date=date(2024, 10, 8),
            event_type="cash_div",
            cash_per_share=Decimal("10.0"),
        ),
    ]
    engine = AdjustmentEngine(events, allow_qfq=True)
    result = engine.calculate_qfq("600519.SH", raw)

    # 除权日前：factor=1-10/100=0.9，qfq=100*0.9=90（与除权日连续）
    assert abs(result.loc[0, "qfq_close"] - 90.0) < 0.01
    # 除权日及最新日：qfq=raw，不受当日事件下调
    assert result.loc[1, "qfq_close"] == 90.0


def test_qfq_latest_equals_raw():
    """qfq 以最新日为基准：最后一个交易日 qfq == raw。"""
    raw = _raw_prices(
        [
            (date(2024, 10, 7), 100.0, 105.0, 99.0, 100.0),
            (date(2024, 10, 8), 90.0, 95.0, 89.0, 90.0),
            (date(2024, 10, 9), 91.0, 96.0, 90.0, 91.0),
        ]
    )
    events = [
        CorporateEvent(
            symbol="600519.SH",
            ex_date=date(2024, 10, 8),
            event_type="cash_div",
            cash_per_share=Decimal("10.0"),
        ),
    ]
    result = AdjustmentEngine(events, allow_qfq=True).calculate_qfq("600519.SH", raw)
    assert result.loc[2, "qfq_close"] == 91.0
    assert abs(result.loc[0, "qfq_close"] - 90.0) < 0.01


def test_hfq_with_cash_div():
    """hfq 以首日为基准：首日不变，除权日及之后按系数上调。"""
    raw = _raw_prices(
        [
            (date(2024, 10, 7), 100.0, 105.0, 99.0, 100.0),
            (date(2024, 10, 8), 90.0, 95.0, 89.0, 90.0),
        ]
    )
    events = [
        CorporateEvent(
            symbol="600519.SH",
            ex_date=date(2024, 10, 8),
            event_type="cash_div",
            cash_per_share=Decimal("10.0"),
        ),
    ]
    result = AdjustmentEngine(events, allow_qfq=True).calculate_hfq("600519.SH", raw)
    assert result.loc[0, "hfq_close"] == 100.0
    assert abs(result.loc[1, "hfq_close"] - 100.0) < 0.01


def test_hfq_basic():
    """后复权基本计算。"""
    raw = _raw_prices(
        [
            (date(2024, 10, 8), 100.0, 105.0, 99.0, 103.0),
        ]
    )
    engine = AdjustmentEngine([], allow_qfq=True)
    result = engine.calculate_hfq("000001.SZ", raw)

    assert "hfq_close" in result.columns
    assert result.loc[0, "hfq_close"] == 103.0  # 无事件，hfq=raw


def test_validate_continuity_pass():
    """连续性校验通过。"""
    raw = _raw_prices(
        [
            (date(2024, 10, 8), 100.0, 105.0, 99.0, 103.0),
            (date(2024, 10, 9), 103.0, 108.0, 102.0, 106.0),
        ]
    )
    engine = AdjustmentEngine([], allow_qfq=True)
    qfq = engine.calculate_qfq("000001.SZ", raw)

    assert engine.validate_continuity("000001.SZ", qfq)


def test_validate_continuity_fail():
    """连续性校验失败（异常跳变）。"""
    raw = _raw_prices(
        [
            (date(2024, 10, 8), 100.0, 105.0, 99.0, 103.0),
            (date(2024, 10, 9), 50.0, 55.0, 49.0, 50.0),  # 暴跌 ~51%
        ]
    )
    engine = AdjustmentEngine([], allow_qfq=True)
    qfq = engine.calculate_qfq("000001.SZ", raw)

    assert not engine.validate_continuity("000001.SZ", qfq)


def test_allotment_factor():
    """配股调整系数。"""
    event = CorporateEvent(
        symbol="600519.SH",
        ex_date=date(2024, 6, 28),
        event_type="allotment",
        alloc_price=Decimal("8.0"),
        alloc_ratio=Decimal("0.3"),  # 10 配 3
    )
    close = Decimal("100.0")
    factor = calculate_adjustment_factor(event, close)
    # factor = (100 + 0.3*8) / (100 * 1.3) = 102.4 / 130 = 0.7877
    expected = (Decimal("100") + Decimal("0.3") * Decimal("8")) / (Decimal("100") * Decimal("1.3"))
    assert abs(factor - expected) < Decimal("0.0001")


def test_unknown_event_type():
    """未知事件类型抛异常。"""
    event = CorporateEvent(
        symbol="600519.SH",
        ex_date=date(2024, 6, 28),
        event_type="unknown",
    )
    with pytest.raises(ValueError, match="未知事件类型"):
        calculate_adjustment_factor(event, Decimal("100.0"))


def test_zero_close_price_raises():
    """除权日前收盘价为 0 抛异常。"""
    event = CorporateEvent(
        symbol="600519.SH",
        ex_date=date(2024, 6, 28),
        event_type="cash_div",
        cash_per_share=Decimal("10.0"),
    )
    with pytest.raises(ValueError, match="必须为正"):
        calculate_adjustment_factor(event, Decimal("0"))


# ---- 复权价交叉校验（quant/data/qfq_validation.py）----


def _qfq_dates(n: int, start: date = date(2024, 1, 1)) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


def _qfq_series(values, start: date = date(2024, 1, 1)) -> pd.Series:
    values = list(values)
    return pd.Series(values, index=_qfq_dates(len(values), start), dtype="float64")


def test_compare_ok_despite_constant_level_offset():
    """绝对价差一个常数倍（基准日不同）仍判通过：收益率一致即可。"""
    ref = _qfq_series([100 * (1.01**i) for i in range(30)])
    local = ref * 1.37
    verdict = compare_qfq_series(local, ref)
    assert verdict["status"] == "ok"
    assert verdict["n_common"] == 30
    assert verdict["mismatches"] == []
    assert verdict["max_level_diff_pct"] == pytest.approx(37.0, abs=0.01)


def test_compare_mismatch_on_return_divergence():
    """某日收益率差 > 阈值 → mismatch，且明细指出该日。"""
    ref = _qfq_series([100.0] * 30)
    values = [100.0] * 30
    values[12] = 103.0  # 本地多出 3% 涨幅 → 两日收益率异常
    local = _qfq_series(values)
    verdict = compare_qfq_series(local, ref)
    assert verdict["status"] == "mismatch"
    assert verdict["max_ret_diff_pct"] == pytest.approx(3.0, abs=0.01)
    assert verdict["mismatches"]
    assert verdict["reason"] and "收益率差异" in verdict["reason"]


def test_compare_unverified_when_overlap_short():
    """共同交易日不足 → unverified（绝不返回 ok）。"""
    local = _qfq_series([100.0] * 10)
    ref = _qfq_series([100.0] * 10, start=date(2024, 3, 1))
    verdict = compare_qfq_series(local, ref)
    assert verdict["status"] == "unverified"
    assert verdict["n_common"] == 0
    assert verdict["max_ret_diff_pct"] is None


def test_compare_unverified_when_reference_empty():
    """对照源空序列 → unverified，不是「校验通过」。"""
    verdict = compare_qfq_series(_qfq_series([100.0] * 30), pd.Series(dtype="float64"))
    assert verdict["status"] == "unverified"


def test_to_close_series_sorts_dedups_and_drops_nonpositive():
    df = pd.DataFrame(
        {
            "date": [date(2024, 1, 3), date(2024, 1, 1), date(2024, 1, 3), date(2024, 1, 2)],
            "close": [3.0, 1.0, 3.5, 0.0],
        }
    )
    series = to_close_series(df, "close")
    assert list(series.index) == [date(2024, 1, 1), date(2024, 1, 3)]
    assert series.loc[date(2024, 1, 3)] == 3.5


def test_reference_qfq_series_asks_adjusted_endpoint():
    class FakeAdapter:
        def __init__(self):
            self.calls = []

        def fetch_daily_adjusted(self, symbol, start, end, *, adjust):
            self.calls.append((symbol, start, end, adjust))
            return pd.DataFrame({"date": [date(2024, 1, 1)], "close": [10.0]})

    adapter = FakeAdapter()
    series = reference_qfq_series(adapter, "600519.SH", date(2024, 1, 1), date(2024, 1, 2))
    assert adapter.calls == [("600519.SH", date(2024, 1, 1), date(2024, 1, 2), "qfq")]
    assert series.loc[date(2024, 1, 1)] == 10.0


def test_resolve_window_defaults_to_last_year():
    local = _qfq_series([100.0] * 5, start=date(2025, 6, 1))
    start, end = resolve_window(local, None, None)
    assert end == date(2025, 6, 5)
    assert start == end - timedelta(days=365)


def test_resolve_window_raises_without_local_data():
    with pytest.raises(ValueError, match="无本地日线"):
        resolve_window(pd.Series(dtype="float64"), None, None)


def test_local_qfq_series_reads_parquet_store(tmp_path):
    """从年分区 Parquet 读原始价并按事件复权。"""
    dates = _qfq_dates(3, start=date(2024, 6, 1))
    raw = pd.DataFrame(
        {
            "date": dates,
            "open": [10.0, 11.0, 9.5],
            "high": [10.5, 11.5, 10.0],
            "low": [9.8, 10.8, 9.2],
            "close": [10.0, 11.0, 9.5],
        }
    )
    store_daily(tmp_path, "000001.SZ", raw)
    series = local_qfq_series(
        "000001.SZ",
        date(2024, 6, 1),
        date(2024, 6, 3),
        data_dir=tmp_path,
        engine=AdjustmentEngine([], allow_qfq=True),
    )
    assert list(series.values) == [10.0, 11.0, 9.5]


def test_local_qfq_series_missing_symbol_is_empty(tmp_path):
    series = local_qfq_series(
        "999999.SZ",
        date(2024, 6, 1),
        date(2024, 6, 3),
        data_dir=tmp_path,
        engine=AdjustmentEngine([], allow_qfq=True),
    )
    assert series.empty
