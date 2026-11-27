from __future__ import annotations

from datetime import date

import pandas as pd

from quant.market_review import (
    _aggregate_etf_subscription_proxy,
    _aggregate_industry_fund_flow,
    _industry_fund_flow,
    _national_team_proxy,
)

DAYS = [date(2026, 11, 18), date(2026, 11, 19), date(2026, 11, 20)]
MAPPING = {"600001.SH": "电力", "600002.SH": "银行"}


def _frame(values: dict[str, list[float | None]], source: str = "akshare_em") -> pd.DataFrame:
    rows = []
    for symbol, amounts in values.items():
        for day, amount in zip(DAYS, amounts, strict=True):
            if amount is not None:
                rows.append(
                    {
                        "trade_date": day,
                        "symbol": symbol,
                        "main_net_amount": amount,
                        "source": source,
                    }
                )
    return pd.DataFrame(rows)


def _item(payload: dict, industry: str) -> dict:
    return next(item for item in payload["items"] if item["industry"] == industry)


def test_industry_flow_calculates_three_day_inflow_and_outflow() -> None:
    payload = _aggregate_industry_fund_flow(
        _frame({"600001.SH": [10, 20, 30], "600002.SH": [-5, -10, -15]}),
        MAPPING,
        DAYS,
    )

    assert payload["status"] == "ready"
    assert payload["source"] == "akshare_em"
    power = _item(payload, "电力")
    bank = _item(payload, "银行")
    assert power["cumulative_amount"] == 60
    assert power["streak_direction"] == "inflow"
    assert power["streak_days"] == 3
    assert [row["amount"] for row in power["daily"]] == [10, 20, 30]
    assert bank["cumulative_amount"] == -30
    assert bank["streak_direction"] == "outflow"


def test_industry_flow_zero_or_mixed_sign_breaks_streak() -> None:
    payload = _aggregate_industry_fund_flow(
        _frame({"600001.SH": [10, 0, 30], "600002.SH": [-5, 10, -15]}),
        MAPPING,
        DAYS,
    )

    assert _item(payload, "电力")["streak_direction"] == "mixed"
    assert _item(payload, "电力")["streak_days"] == 0
    assert _item(payload, "银行")["streak_direction"] == "mixed"


def test_industry_flow_missing_day_never_becomes_zero_or_cumulative() -> None:
    payload = _aggregate_industry_fund_flow(
        _frame({"600001.SH": [10, None, 30], "600002.SH": [-5, -10, -15]}),
        MAPPING,
        DAYS,
    )

    assert payload["status"] == "partial"
    power = _item(payload, "电力")
    assert power["daily"][1]["amount"] is None
    assert power["cumulative_amount"] is None
    assert power["streak_direction"] is None


def test_industry_flow_rejects_mixed_sources() -> None:
    frame = _frame({"600001.SH": [10, 20, 30], "600002.SH": [-5, -10, -15]})
    frame.loc[frame["trade_date"] == DAYS[1], "source"] = "akshare_ths"
    payload = _aggregate_industry_fund_flow(frame, MAPPING, DAYS)

    assert payload["status"] == "incomparable"
    assert payload["source"] is None
    assert all(item["cumulative_amount"] is None for item in payload["items"])


def test_industry_flow_requires_coverage() -> None:
    mapping = {**MAPPING, "600003.SH": "电力"}
    payload = _aggregate_industry_fund_flow(
        _frame({"600001.SH": [10, 20, 30], "600002.SH": [-5, -10, -15]}),
        mapping,
        DAYS,
    )

    assert payload["status"] == "partial"
    assert payload["days"][0]["covered_symbols"] == 2
    assert payload["days"][0]["expected_symbols"] == 3
    assert _item(payload, "电力")["cumulative_amount"] is None


class _MappingCursor:
    def __init__(self) -> None:
        self.sql = ""
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params) -> None:
        self.sql = " ".join(sql.split())
        self.params = params

    def fetchall(self):
        return [("600001.SH", "电力")]


class _MappingConn:
    def __init__(self) -> None:
        self.cursor_instance = _MappingCursor()

    def cursor(self):
        return self.cursor_instance


def test_industry_mapping_uses_analysis_date_as_of(monkeypatch) -> None:
    conn = _MappingConn()
    monkeypatch.setattr(
        "quant.market_review.load_fund_flow",
        lambda _conn, _start, _end: pd.DataFrame(),
    )

    _industry_fund_flow(conn, DAYS)

    assert "effective_date <= %s" in conn.cursor_instance.sql
    assert conn.cursor_instance.params == (DAYS[-1],)


def _etf_frame() -> pd.DataFrame:
    rows = []
    previous = date(2026, 11, 17)
    for symbol, name, shares, price in (
        ("510300.SH", "沪深300ETF", [100, 110, 120, 130], 2),
        ("510050.SH", "上证50ETF", [200, 190, 180, 170], 4),
    ):
        for day, value in zip([previous, *DAYS], shares, strict=True):
            rows.append(
                {
                    "trade_date": day,
                    "symbol": symbol,
                    "name": name,
                    "shares": value,
                    "reference_price": price,
                    "source": "exchange_em",
                }
            )
    return pd.DataFrame(rows)


def test_national_team_proxy_loads_previous_open_day_baseline(monkeypatch) -> None:
    calls = []

    def _load(conn, start, end, *, symbols):
        calls.append((conn, start, end, symbols))
        return _etf_frame()

    monkeypatch.setattr("quant.market_review.load_etf_shares", _load)
    monkeypatch.setattr(
        "quant.market_review.CORE_ETFS",
        {"510300.SH": "沪深300ETF", "510050.SH": "上证50ETF"},
    )
    conn = object()

    payload = _national_team_proxy(conn, [date(2026, 11, 17), *DAYS])

    assert calls == [
        (
            conn,
            date(2026, 11, 17),
            DAYS[-1],
            ["510300.SH", "510050.SH"],
        )
    ]
    assert payload["trade_dates"] == [day.isoformat() for day in DAYS]
    assert payload["status"] == "ready"


def test_etf_proxy_uses_previous_open_day_and_estimates_amount() -> None:
    etfs = {"510300.SH": "沪深300ETF", "510050.SH": "上证50ETF"}
    payload = _aggregate_etf_subscription_proxy(_etf_frame(), DAYS, date(2026, 11, 17), etfs)

    assert payload["status"] == "ready"
    assert payload["cumulative_estimated_amount"] == -60
    assert [row["estimated_amount"] for row in payload["days"]] == [-20, -20, -20]
    first = payload["items"][0]
    assert first["daily"][0]["share_change"] == 10
    assert first["cumulative_estimated_amount"] == 60
    assert "不能识别申购主体" in payload["disclaimer"]


def test_etf_proxy_missing_previous_share_or_price_returns_null() -> None:
    etfs = {"510300.SH": "沪深300ETF", "510050.SH": "上证50ETF"}
    frame = _etf_frame()
    frame = frame[~((frame["symbol"] == "510300.SH") & (frame["trade_date"] == date(2026, 11, 17)))]
    frame.loc[
        (frame["symbol"] == "510050.SH") & (frame["trade_date"] == DAYS[1]),
        "reference_price",
    ] = None

    payload = _aggregate_etf_subscription_proxy(frame, DAYS, date(2026, 11, 17), etfs)

    assert payload["status"] == "partial"
    assert payload["cumulative_estimated_amount"] is None
    assert payload["items"][0]["daily"][0]["share_change"] is None
    assert payload["items"][1]["daily"][1]["estimated_amount"] is None
    assert payload["days"][0]["is_complete"] is False
