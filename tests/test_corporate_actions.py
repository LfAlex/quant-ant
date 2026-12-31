"""票 95：公司行动在持仓层记账。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from quant.account import Account, CorporateActionError, Position
from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.data.adjust import CorporateEvent
from quant.pipeline import backend as backend_module
from quant.pipeline.backend import DefaultBackend
from quant.strategy.config import StrategyConfig
from quant.strategy.engine import ConfigurableStrategy

DATES = pd.bdate_range("2024-12-02", periods=10)
SYMBOL = "600000.SH"


def _date(index: int) -> date:
    return DATES[index].date()


def _config() -> StrategyConfig:
    return StrategyConfig.model_validate(
        {
            "name": "公司行动测试",
            "factors": [{"name": "test_score", "weight": 1.0}],
            "selection": {"top_n": 1, "weighting": "equal"},
            "backtest": {
                "start": _date(0).isoformat(),
                "end": _date(len(DATES) - 1).isoformat(),
            },
        },
        context={"known_factors": {"test_score"}},
    )


def _bars(
    *,
    raw: bool = True,
    cash_only: bool = False,
    raw_follow_after_ex: bool = True,
) -> pd.DataFrame:
    """构造窗口：第 3 个交易日除权，后复权价保持 10，原始价按事件下调。"""
    action_index = 3
    cash = 0.5
    ratio = 0.0 if cash_only else 1.0
    rows = []
    for index, day in enumerate(DATES):
        if raw:
            if index < action_index:
                price = 10.0
            elif raw_follow_after_ex:
                price = (10.0 - cash) / (1.0 + ratio)
            else:
                price = 10.0
        else:
            price = 10.0
        row = {
            "trade_date": day,
            "symbol": SYMBOL,
            "open": 10.0,
            "high": 10.2,
            "low": 9.8,
            "close": 10.0,
            "volume": 5_000_000.0,
        }
        if raw:
            row.update(
                {
                    f"raw_{column}": value
                    for column, value in (
                        ("open", price),
                        ("high", price * 1.02),
                        ("low", price * 0.98),
                        ("close", price),
                    )
                }
            )
        rows.append(row)
    return pd.DataFrame(rows)


def _events(*, cash: float = 0.5, ratio: float = 1.0) -> list[CorporateEvent]:
    ex_date = _date(3)
    result = [
        CorporateEvent(
            symbol=SYMBOL,
            ex_date=ex_date,
            event_type="cash_div",
            cash_per_share=Decimal(str(cash)),
            source="test",
        )
    ]
    if ratio > 0:
        result.append(
            CorporateEvent(
                symbol=SYMBOL,
                ex_date=ex_date,
                event_type="share_div",
                share_ratio=Decimal(str(ratio)),
                source="test",
            )
        )
    return result


def _meta() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": 100.0,
            "industry": "电子",
            "roe": 0.20,
            "debt_ratio": 0.4,
        },
        index=pd.MultiIndex.from_product([DATES, [SYMBOL]], names=["trade_date", "symbol"]),
    )


def _run(
    *,
    bars: pd.DataFrame,
    events: list[CorporateEvent] | None = None,
):
    if events is not None:
        bars.attrs["corporate_events"] = events
    config = _config()
    strategy = ConfigurableStrategy(
        config,
        factor_panels={
            "test_score": pd.DataFrame({SYMBOL: 1.0}, index=DATES),
        },
        meta=_meta(),
    )
    settings = StrategyRunSettings(
        start=_date(0),
        end=_date(len(DATES) - 1),
        slippage=0.0,
        impact_coef=0.0,
        max_impact=0.0,
        dividend_tax_rate=0.0,
    )
    benchmark = pd.Series(3000.0, index=DATES)
    return run_strategy_backtest(
        strategy,
        bars,
        benchmark,
        settings,
        rebalance="monthly",
    )


def _account_with_position(*, quantity: int = 1000, cash: str = "100000") -> Account:
    account = Account(account_id="test", cash=Decimal(cash))
    account.current_date = date(2024, 12, 4)
    account.positions[SYMBOL] = Position(
        symbol=SYMBOL,
        quantity=quantity,
        available_quantity=quantity,
        avg_cost=Decimal("10"),
    )
    return account


def test_account_applies_bonus_and_cash_dividend() -> None:
    account = _account_with_position()
    cash_event = _events(ratio=0.0)[0]
    share_event = _events(ratio=1.0)[1]

    cash_record = account.apply_corporate_event(cash_event)
    share_record = account.apply_corporate_event(share_event)
    position = account.positions[SYMBOL]

    assert cash_record["cash_delta"] == pytest.approx(500.0)
    assert share_record["shares_added"] == 1000
    assert position.quantity == 2000
    assert position.available_quantity == 2000
    assert position.avg_cost == Decimal("5")
    assert account.cash == Decimal("100500")
    assert [item["status"] for item in account.corporate_actions] == ["applied", "applied"]


def test_account_allotment_requires_cash_and_records_rejection() -> None:
    event = CorporateEvent(
        symbol=SYMBOL,
        ex_date=_date(3),
        event_type="allotment",
        alloc_price=Decimal("5"),
        alloc_ratio=Decimal("0.3"),
        source="test",
    )
    poor = _account_with_position(cash="1000")
    record = poor.apply_corporate_event(event)
    assert record["status"] == "rejected"
    assert record["reason"] == "insufficient_cash"
    assert poor.positions[SYMBOL].quantity == 1000
    assert poor.cash == Decimal("1000")

    rich = _account_with_position(cash="10000")
    record = rich.apply_corporate_event(event)
    position = rich.positions[SYMBOL]
    assert record["status"] == "applied"
    assert position.quantity == 1300
    assert rich.cash == Decimal("8500")
    assert position.avg_cost == Decimal("11500") / Decimal("1300")


def test_account_applies_configured_dividend_tax_rate() -> None:
    account = _account_with_position()
    record = account.apply_corporate_event(_events(ratio=0.0)[0], dividend_tax_rate=Decimal("0.1"))
    assert record["cash_delta"] == pytest.approx(450.0)
    assert account.cash == Decimal("100450")


def test_account_rejects_missing_action_fields() -> None:
    account = _account_with_position()
    with pytest.raises(CorporateActionError, match="cash_per_share"):
        account.apply_corporate_event(
            CorporateEvent(
                symbol=SYMBOL,
                ex_date=_date(3),
                event_type="cash_div",
                cash_per_share=Decimal("0"),
            )
        )


def test_runner_books_bonus_and_dividend_without_double_count() -> None:
    bars = _bars(raw=True)
    result = _run(bars=bars, events=_events())

    dividend = next(item for item in result.corporate_actions if item["event_type"] == "cash_div")
    bonus = next(item for item in result.corporate_actions if item["event_type"] == "share_div")
    assert dividend["status"] == "applied"
    assert bonus["status"] == "applied"
    quantity = int(dividend["quantity_before"])
    assert bonus["quantity_after"] == quantity * 2
    assert dividend["cash_delta"] == pytest.approx(quantity * 0.5)
    assert bonus["quantity_after"] == int(bonus["quantity_before"]) * 2

    baseline = _run(bars=_bars(raw=True), events=None)
    # 旧口径只改价格不记账：10 送 10 后净值几乎腰斩；记账后应接近除权前市值。
    assert result.final_nav > baseline.final_nav * 1.8
    assert result.final_nav == pytest.approx(1_000_000, rel=0.01)


def test_same_day_bonus_and_transfer_ratios_are_summed() -> None:
    ex_date = _date(3)
    events = [
        CorporateEvent(
            symbol=SYMBOL,
            ex_date=ex_date,
            event_type="cash_div",
            cash_per_share=Decimal("0.5"),
        ),
        CorporateEvent(
            symbol=SYMBOL,
            ex_date=ex_date,
            event_type="share_div",
            share_ratio=Decimal("0.5"),
        ),
        CorporateEvent(
            symbol=SYMBOL,
            ex_date=ex_date,
            event_type="transfer",
            share_ratio=Decimal("0.5"),
        ),
    ]
    result = _run(bars=_bars(raw=True), events=events)
    share_record = next(
        item for item in result.corporate_actions if item["event_type"] in ("share_div", "transfer")
    )
    assert share_record["quantity_after"] == int(share_record["quantity_before"]) * 2


def test_cash_dividend_accounting_matches_dividend_total() -> None:
    bars = _bars(raw=True, cash_only=True)
    with_actions = _run(bars=bars.copy(), events=_events(ratio=0.0))
    without_actions = _run(bars=bars.copy(), events=None)
    dividend = next(
        item for item in with_actions.corporate_actions if item["event_type"] == "cash_div"
    )
    expected = float(dividend["cash_delta"])
    assert with_actions.final_nav - without_actions.final_nav == pytest.approx(expected, abs=1.0)


def test_hfq_only_bars_do_not_double_book_dividends() -> None:
    with_events = _run(bars=_bars(raw=False), events=_events(ratio=0.0))
    without_events = _run(bars=_bars(raw=False), events=None)

    assert all(item["status"] == "skipped" for item in with_events.corporate_actions)
    assert all(item["cash_delta"] == 0 for item in with_events.corporate_actions)
    assert with_events.final_nav == pytest.approx(without_events.final_nav)
    assert with_events.degraded is True
    assert any("raw_price_unavailable" in reason for reason in with_events.degraded_reasons)


def test_backtest_inputs_keep_raw_execution_prices_and_events(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = DefaultBackend(object(), tmp_path)  # type: ignore[arg-type]
    start, end = _date(0), _date(1)
    long = pd.DataFrame(
        {
            "date": [start],
            "symbol": [SYMBOL],
            "open": [9.0],
            "high": [11.0],
            "low": [8.0],
            "close": [10.0],
            "hfq_open": [18.0],
            "hfq_high": [22.0],
            "hfq_low": [16.0],
            "hfq_close": [20.0],
        }
    )
    meta = pd.DataFrame(
        {"board": ["主板"]},
        index=pd.MultiIndex.from_tuples([(start, SYMBOL)], names=["trade_date", "symbol"]),
    )
    in_range = CorporateEvent(symbol=SYMBOL, ex_date=start, event_type="cash_div")
    outside = CorporateEvent(symbol=SYMBOL, ex_date=end + timedelta(days=1), event_type="cash_div")
    other = CorporateEvent(symbol="000001.SZ", ex_date=start, event_type="cash_div")

    monkeypatch.setattr(backend, "_backtest_symbols", lambda *args: [SYMBOL])
    monkeypatch.setattr(backend, "_load_panels", lambda *args: {})
    monkeypatch.setattr(backend, "_load_long_prices", lambda *args: long)
    monkeypatch.setattr(backend, "_build_meta", lambda *args, **kwargs: meta)
    monkeypatch.setattr(backend_module, "load_events", lambda conn: [in_range, outside, other])
    monkeypatch.setattr(
        backend_module,
        "load_index_daily",
        lambda *args: pd.DataFrame({"trade_date": [start], "close": [3000.0]}),
    )

    config = SimpleNamespace(backtest=SimpleNamespace(benchmark="000300.SH"))
    _, _, bars, _ = backend.backtest_inputs(  # type: ignore[arg-type]
        config, start, end, symbols=[SYMBOL]
    )

    assert bars.loc[0, "close"] == 20.0
    assert bars.loc[0, "raw_close"] == 10.0
    assert bars.attrs["corporate_events"] == [in_range]


def test_missing_event_fields_degrade_without_crashing() -> None:
    broken = CorporateEvent(
        symbol=SYMBOL,
        ex_date=_date(3),
        event_type="cash_div",
        cash_per_share=Decimal("0"),
    )
    result = _run(bars=_bars(raw=True), events=[broken])
    assert result.degraded is True
    assert any("cash_per_share" in reason for reason in result.degraded_reasons)
    assert result.corporate_actions[0]["status"] == "skipped"
    assert result.final_nav > 0
