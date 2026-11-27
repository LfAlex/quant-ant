"""票 06 测试：QueryAdapter 统一读库。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from quant.data.adjust import AdjustmentEngine, CorporateEvent
from quant.data.query import LocalQueryAdapter


def _create_test_data(tmp_path: Path) -> tuple[Path, list[CorporateEvent]]:
    """创建测试用的 Parquet 数据和事件。"""
    data_dir = tmp_path / "data"
    daily_dir = data_dir / "daily" / "year=2024"
    daily_dir.mkdir(parents=True)

    # 600519.SH 测试数据
    df_600519 = pd.DataFrame(
        {
            "date": [date(2024, 10, 7), date(2024, 10, 8), date(2024, 10, 9)],
            "open": [1800.0, 1910.0, 1700.0],
            "high": [1850.0, 1910.0, 1700.0],
            "low": [1790.0, 1680.18, 1590.0],
            "close": [1800.0, 1723.0, 1595.15],
            "volume": [30000, 194709, 120197],
            "amount": [5.4e10, 3.5e10, 1.97e10],
        }
    )
    df_600519.to_parquet(daily_dir / "symbol=600519.SH.parquet", index=False)

    # 000001.SZ 测试数据
    df_000001 = pd.DataFrame(
        {
            "date": [date(2024, 10, 8), date(2024, 10, 9)],
            "open": [10.0, 10.5],
            "high": [10.5, 11.0],
            "low": [9.9, 10.3],
            "close": [10.3, 10.8],
            "volume": [100000, 120000],
            "amount": [1.0e9, 1.3e9],
        }
    )
    df_000001.to_parquet(daily_dir / "symbol=000001.SZ.parquet", index=False)

    # 事件数据
    events = [
        CorporateEvent(
            symbol="600519.SH",
            ex_date=date(2024, 10, 8),
            event_type="cash_div",
            cash_per_share=Decimal("10.0"),
        ),
    ]

    return data_dir, events


def test_get_price_raw(tmp_path):
    """get_price raw 模式返回原始价。"""
    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    result = adapter.get_price(["600519.SH"], date(2024, 10, 7), date(2024, 10, 9), adjust="raw")

    assert len(result) == 3
    assert "close" in result.columns
    assert result.loc[result["date"] == date(2024, 10, 8), "close"].iloc[0] == 1723.0


def test_get_price_qfq(tmp_path):
    """get_price qfq 模式返回前复权价。"""
    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    result = adapter.get_price(["600519.SH"], date(2024, 10, 7), date(2024, 10, 9), adjust="qfq")

    assert len(result) == 3
    assert "qfq_close" in result.columns
    # qfq 价格应该存在且为数值
    assert result["qfq_close"].notna().all()  # type: ignore[union-attr]


def test_get_price_hfq(tmp_path):
    """get_price hfq 模式返回后复权价。"""
    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    result = adapter.get_price(["600519.SH"], date(2024, 10, 7), date(2024, 10, 9), adjust="hfq")

    assert len(result) == 3
    assert "hfq_close" in result.columns


def test_get_price_multiple_symbols(tmp_path):
    """get_price 支持多只股票。"""
    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    result = adapter.get_price(
        ["600519.SH", "000001.SZ"],
        date(2024, 10, 8),
        date(2024, 10, 9),
        adjust="raw",
    )

    # 600519: 2 days (10-8, 10-9), 000001: 2 days (10-8, 10-9)
    assert len(result) == 4
    assert "symbol" in result.columns
    assert set(result["symbol"].unique()) == {"600519.SH", "000001.SZ"}


def test_get_price_empty_result(tmp_path):
    """get_price 无数据时返回空 DataFrame。"""
    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    result = adapter.get_price(["999999.SH"], date(2024, 10, 8), date(2024, 10, 9), adjust="raw")

    assert result.empty


def test_get_price_invalid_adjust(tmp_path):
    """get_price 无效 adjust 参数抛异常。"""
    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    with pytest.raises(ValueError, match="adjust 参数必须为"):
        adapter.get_price(["600519.SH"], date(2024, 10, 8), date(2024, 10, 9), adjust="invalid")


def test_get_financial_not_implemented(tmp_path):
    """get_financial 需要数据库连接（mock 连接返回空结果）。"""
    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value.__enter__ = MagicMock(return_value=mock_cursor)
    mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    mock_cursor.fetchone.return_value = None  # 无数据

    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    result = adapter.get_financial("600519.SH", "2024Q3", date(2024, 10, 9))
    assert result.empty  # 无数据时返回空 DataFrame


def test_get_factor_reads_stored_values(tmp_path):
    """get_factor 从 data/factors/ 分区读因子值，输出长表。"""
    from quant.factor.storage import store_factor_values

    data_dir, events = _create_test_data(tmp_path)
    values = pd.DataFrame(
        {
            "600519.SH": [1.5, 2.0],
            "000001.SZ": [-0.5, 0.25],
        },
        index=[date(2024, 10, 8), date(2024, 10, 9)],
    )
    store_factor_values(data_dir, "momentum_20d", values)

    adapter = LocalQueryAdapter(MagicMock(), data_dir, AdjustmentEngine(events))

    result = adapter.get_factor("momentum_20d", [date(2024, 10, 9)])
    assert list(result.columns) == ["factor", "date", "symbol", "value"]
    assert len(result) == 2
    assert set(result["symbol"]) == {"600519.SH", "000001.SZ"}
    assert float(result[result["symbol"] == "600519.SH"]["value"].iloc[0]) == 2.0


def test_get_factor_skips_dates_without_values(tmp_path):
    """请求日期缺当日分区时只返回有值的日期，不报错。"""
    from quant.factor.storage import store_factor_values

    data_dir, events = _create_test_data(tmp_path)
    values = pd.DataFrame({"600519.SH": [1.5]}, index=[date(2024, 10, 8)])
    store_factor_values(data_dir, "momentum_20d", values)

    adapter = LocalQueryAdapter(MagicMock(), data_dir, AdjustmentEngine(events))

    result = adapter.get_factor("momentum_20d", [date(2024, 10, 8), date(2024, 10, 10)])
    assert list(result["date"]) == [date(2024, 10, 8)]


def test_get_factor_unknown_factor_raises(tmp_path):
    """未落库的因子必须显式报错，不能静默返回空表。"""
    data_dir, events = _create_test_data(tmp_path)
    adapter = LocalQueryAdapter(MagicMock(), data_dir, AdjustmentEngine(events))

    with pytest.raises(KeyError, match="无存储值"):
        adapter.get_factor("no_such_factor", [date(2024, 10, 9)])


def test_get_factor_numeric_id_resolves_through_registry(tmp_path, monkeypatch):
    """数字 id 经 factor 注册表解析为因子名后再读分区。"""
    import quant.factor.registry as registry
    from quant.factor.storage import store_factor_values

    data_dir, events = _create_test_data(tmp_path)
    spec = registry.FactorSpec(
        name="mom_uid",
        category="tech",
        func_name="mom_uid",
        display_name="测试动量",
        description="定义、计算、数据和判断意义完整的测试说明。",
    )
    monkeypatch.setattr(registry, "get_factor_spec", lambda conn, fid: spec)
    store_factor_values(
        data_dir,
        "mom_uid",
        pd.DataFrame({"600519.SH": [3.0]}, index=[date(2024, 10, 8)]),
    )
    adapter = LocalQueryAdapter(MagicMock(), data_dir, AdjustmentEngine(events))

    result = adapter.get_factor("7", [date(2024, 10, 8)])
    assert result["factor"].iloc[0] == "mom_uid"
    assert float(result["value"].iloc[0]) == 3.0


def test_get_factor_unknown_numeric_id_raises(tmp_path, monkeypatch):
    """注册表查不到的数字 id 显式报错。"""
    import quant.factor.registry as registry

    data_dir, events = _create_test_data(tmp_path)
    monkeypatch.setattr(registry, "get_factor_spec", lambda conn, fid: None)
    adapter = LocalQueryAdapter(MagicMock(), data_dir, AdjustmentEngine(events))

    with pytest.raises(KeyError, match="未在 factor 注册表"):
        adapter.get_factor("999", [date(2024, 10, 8)])


def test_get_factor_no_dates_returns_empty(tmp_path):
    data_dir, events = _create_test_data(tmp_path)
    adapter = LocalQueryAdapter(MagicMock(), data_dir, AdjustmentEngine(events))
    assert adapter.get_factor("momentum_20d", []).empty


def test_query_adapter_protocol(tmp_path):
    """LocalQueryAdapter 实现 QueryAdapter 协议。"""
    from quant.data.query import QueryAdapter

    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    assert isinstance(adapter, QueryAdapter)


def test_edge_case_suspension_day(tmp_path):
    """边界场景：停牌日（数据缺失）不报错。"""
    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    # 查询包含不存在的日期
    result = adapter.get_price(
        ["600519.SH"],
        date(2024, 10, 1),  # 无数据
        date(2024, 10, 9),
        adjust="raw",
    )

    # 应只返回有数据的日期
    assert len(result) == 3
    assert result["date"].min() == date(2024, 10, 7)


def test_edge_case_ex_dividend_day(tmp_path):
    """边界场景：除权日复权连续性。"""
    data_dir, events = _create_test_data(tmp_path)
    mock_conn = MagicMock()
    engine = AdjustmentEngine(events)
    adapter = LocalQueryAdapter(mock_conn, data_dir, engine)

    result = adapter.get_price(
        ["600519.SH"],
        date(2024, 10, 7),
        date(2024, 10, 9),
        adjust="qfq",
    )

    # 除权日前后 qfq_close 应该连续
    qfq_values = result.sort_values("date")["qfq_close"].tolist()
    for i in range(1, len(qfq_values)):
        # 相邻日期复权价差异不应超过 20%（正常波动）
        diff_pct = abs(qfq_values[i] - qfq_values[i - 1]) / qfq_values[i - 1]
        assert diff_pct < 0.2, f"除权日复权价跳变过大：{diff_pct}"
