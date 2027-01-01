import pandas as pd

from scripts.audit_daily_bars import audit_bars


def test_vwap_details_only_include_active_anomalies():
    rows = pd.DataFrame(
        {
            "date": ["2024-01-02", "2024-01-03", "2024-01-04"],
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10,
            "volume": 2,
            "amount": [2000, 2400, 2400],
            "tradestatus": [1, None, 0],
        },
        index=pd.Index([8, 8, 9]),
    )
    details = []
    assert audit_bars(rows, 2024, vwap_details=details) == {"vwap_outside_range": 1}
    assert details == [
        {
            "date": "2024-01-03",
            "low": 9,
            "high": 11,
            "volume_lots": 2,
            "amount": 2400,
            "implied_price": 12,
        }
    ]


def test_audit_flags_corrupt_rows_but_allows_suspension():
    rows = pd.DataFrame(
        {
            "date": ["2024-01-01", "2024-01-01", "2023-12-29"],
            "open": [10, 10, None],
            "high": [11, 9, None],
            "low": [9, 9, None],
            "close": [10, 10, None],
            "volume": [100, -1, 0],
            "tradestatus": [1, 1, 0],
        }
    )
    assert audit_bars(rows, 2024) == {
        "wrong_year_or_date": 1,
        "duplicate_date": 1,
        "invalid_ohlc": 1,
        "invalid_volume": 1,
    }


def test_volume_hypotheses_require_integer_shares_and_half_even_rounding():
    from scripts.audit_daily_bars import volume_hypothesis

    def classify(lots: float, amount: float) -> str:
        return volume_hypothesis({"low": 10.0, "high": 10.0, "volume_lots": lots, "amount": amount})

    assert classify(2.0, 1500) == "lot_rounding"
    assert classify(1.0, 1500) == "unexplained"
    assert classify(1.0, 1490) == "lot_rounding"
    assert classify(1.0, 1491) == "unexplained"
    assert classify(100.0, 1000) == "shares_instead_of_lots"
    assert classify(0.0, 1000) == "invalid_input"


def test_benchmark_accepts_year_or_single_partition(tmp_path):
    import pytest

    from scripts.benchmark_backtest import load_bars

    with pytest.raises(ValueError, match="没有日线分区"):
        load_bars(tmp_path)
    for symbol in ("600000.SH", "000001.SZ"):
        path = tmp_path / f"symbol={symbol}.parquet"
        pd.DataFrame({"date": ["2024-01-02"], "close": [10]}).to_parquet(path)
        assert load_bars(path)["symbol"].tolist() == [symbol]
    bars = load_bars(tmp_path)
    assert bars["symbol"].tolist() == ["000001.SZ", "600000.SH"]
    assert bars["trade_date"].nunique() == 1


def test_liquidity_quarantine_preserves_valuation_and_open_availability():
    from quant.backtest.strategy_runner import prepare_bars
    from quant.data.bar_quality import isolate_liquidity
    from quant.pipeline.backend import to_hfq_bars

    original = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-02", periods=3),
            "symbol": "920033.BJ",
            "volume": [100, 100, 0],
            "amount": [100000, 70000, 0],
            "turnover_rate": 0.02,
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10,
            "hfq_open": 20,
            "hfq_high": 22,
            "hfq_low": 18,
            "hfq_close": 20,
        }
    )
    clean = isolate_liquidity(original)
    assert original.loc[1, "volume"] == 100
    assert clean.loc[1, ["volume", "amount", "turnover_rate"]].isna().all()
    assert clean["invalid_liquidity"].tolist() == [False, True, False]
    bars = prepare_bars(to_hfq_bars(clean))
    assert bars["_suspended"].tolist() == [False, False, True]
    assert bars["volume"].iloc[0] == 10000
    assert pd.isna(bars["volume"].iloc[1])
    assert bars["close"].iloc[1] == 20
