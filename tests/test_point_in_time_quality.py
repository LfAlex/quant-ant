from datetime import date
from unittest.mock import MagicMock

import pandas as pd
import pytest

from quant.data.ingestion.akshare_adapter import _normalize_daily as ak_daily
from quant.data.ingestion.baostock_adapter import _normalize_daily as bs_daily
from quant.data.ingestion.cross_validation import cross_validate_symbol
from quant.data.ingestion.tencent_adapter import normalize_tencent_daily
from quant.factor.engine import FactorData
from quant.factor.factors.main_net_flow import main_net_flow_5d
from quant.factor.factors.momentum import momentum_20
from quant.factor.factors.roe_ttm import roe_ttm
from quant.pipeline.backend import DefaultBackend, merge_financial_history, to_hfq_bars
from scripts.audit_daily_bars import audit_bars


@pytest.mark.parametrize("factor", [momentum_20, roe_ttm, main_net_flow_5d])
def test_future_changes_do_not_rewrite_prior_scores(factor):
    days = pd.date_range("2025-01-01", periods=60)

    def compute(panel):
        data = FactorData(hfq_close=panel, roe=panel, main_net_flow=panel, circ_mv=panel + 5)
        return factor(data, {})

    panel = pd.DataFrame({"A": range(1, 61)}, index=days, dtype=float)
    baseline = compute(panel.iloc[:40])
    assert baseline.notna().any().any()
    panel.iloc[40:] = 1e8
    pd.testing.assert_frame_equal(baseline, compute(panel).iloc[:40])


def test_financial_visibility_is_per_symbol_and_includes_prior_disclosures(tmp_path):
    days = [date(2025, 1, 3), date(2025, 1, 6)]
    history = pd.DataFrame(
        {
            "symbol": ["A", "A", "B"],
            "avail_date": [date(2024, 12, 31), date(2025, 1, 4), days[1]],
            "roe": [1.0, 2.0, 3.0],
        }
    )
    frame = pd.DataFrame({"date": [days[1], days[0], days[0]], "symbol": ["A", "B", "A"]})
    merged = merge_financial_history(frame, history)
    assert merged.roe.iloc[0] == 2 and pd.isna(merged.roe.iloc[1]) and merged.roe.iloc[2] == 1
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.fetchall.return_value = list(
        history[["avail_date", "symbol", "roe"]].itertuples(index=False, name=None)
    )
    panel = DefaultBackend(conn, tmp_path)._pit_financial_panel(
        ["A", "B"], "roe", days[1], pd.Index(days)
    )
    assert panel.A.tolist() == [1.0, 2.0]
    assert pd.isna(panel.B.iloc[0]) and panel.B.iloc[1] == 3


def test_daily_sources_normalize_lots_and_yuan_before_execution():
    day = date(2025, 1, 3)
    symbol = "600000.SH"
    raw = pd.DataFrame(
        [dict(date=day, open=10, high=10, low=10, close=10, volume=10000, amount=100000)]
    )
    ak = ak_daily(raw.assign(turnover=0.01), symbol)
    bs = bs_daily(raw.assign(turn=1, pctChg=0, tradestatus=1, isST=0), symbol)
    tx = normalize_tencent_daily([[str(day), 10, 10, 10, 10, 10000, 0, 1, 10]], symbol)
    for source in [ak, bs, tx]:
        assert source.volume.iloc[0] == 100 and source.amount.iloc[0] == 100000
        assert not audit_bars(source, 2025)
        bars = to_hfq_bars(source.assign(hfq_open=10, hfq_close=10, hfq_low=10, hfq_high=10))
        assert bars.volume.iloc[0] == 10000
        assert to_hfq_bars(bars).volume.iloc[0] == 10000
    left, right = MagicMock(), MagicMock()
    left.fetch_daily.return_value = ak
    right.fetch_daily.return_value = bs.assign(amount=10)
    assert [row["field"] for row in cross_validate_symbol(symbol, [day], left, right)] == ["amount"]
    assert audit_bars(bs.assign(amount=10), 2025) == {"vwap_outside_range": 1}
    assert not audit_bars(bs.assign(tradestatus=0, volume=None, amount=None), 2025)
