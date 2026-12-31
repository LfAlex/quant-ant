"""票 93：制度参数时间表与撮合/费用查表。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from quant.backtest.market_rules import (
    RuleBook,
    RuleSetMissing,
    classify_board,
    default_rule_book,
    load_rule_book,
    market_of,
    resolve_rule,
)
from quant.fees import FeeCalculator
from quant.matcher import OrderSide

BOOK = default_rule_book()


def test_stamp_tax_halves_on_2023_08_28():
    calc = FeeCalculator(BOOK)
    before = calc.calculate_fee(
        "600000.SH", OrderSide.SELL, Decimal("10"), 10000, date(2023, 8, 25)
    )
    after = calc.calculate_fee("600000.SH", OrderSide.SELL, Decimal("10"), 10000, date(2023, 8, 28))

    assert before.stamp_tax == Decimal("100")
    assert after.stamp_tax == Decimal("50")

    # 买入不收印花税
    buy = calc.calculate_fee("600000.SH", OrderSide.BUY, Decimal("10"), 10000, date(2023, 8, 28))
    assert buy.stamp_tax == Decimal("0")


def test_gem_price_limit_switches_on_2020_08_24():
    assert BOOK.resolve_symbol("300001.SZ", date(2020, 8, 21)).price_limit_pct == Decimal("0.10")
    assert BOOK.resolve_symbol("300001.SZ", date(2020, 8, 24)).price_limit_pct == Decimal("0.20")


def test_board_limits_and_transfer_fees():
    assert BOOK.resolve_symbol("830799.BJ", date(2022, 6, 1)).price_limit_pct == Decimal("0.30")
    assert BOOK.resolve_symbol("688981.SH", date(2022, 6, 1)).price_limit_pct == Decimal("0.20")
    assert BOOK.resolve_symbol(
        "000001.SZ", date(2022, 6, 1), is_st=True
    ).price_limit_pct == Decimal("0.05")
    # 过户费：沪市 2022-04-29 起调低，深市同年才开始收取
    assert BOOK.resolve("sh_main", date(2022, 4, 28)).transfer_fee_rate == Decimal("0.00002")
    assert BOOK.resolve("sh_main", date(2022, 4, 29)).transfer_fee_rate == Decimal("0.00001")
    assert BOOK.resolve("sz_main", date(2022, 4, 28)).transfer_fee_rate == Decimal("0")
    assert BOOK.resolve("sz_main", date(2022, 4, 29)).transfer_fee_rate == Decimal("0.00001")


def test_min_commission_applies_to_small_trades():
    calc = FeeCalculator(BOOK)
    fee = calc.calculate_fee("600000.SH", OrderSide.BUY, Decimal("10"), 100, date(2023, 8, 28))
    assert fee.commission == Decimal("5")


def test_fee_is_multiplier_over_base_rate():
    base = FeeCalculator(BOOK).calculate_fee(
        "600000.SH", OrderSide.BUY, Decimal("10"), 10000, date(2023, 8, 28)
    )
    doubled = FeeCalculator(BOOK, commission_multiplier=2.0).calculate_fee(
        "600000.SH", OrderSide.BUY, Decimal("10"), 10000, date(2023, 8, 28)
    )
    assert base.commission == Decimal("30")
    assert doubled.commission == Decimal("60")


def test_missing_rule_raises_instead_of_falling_back():
    with pytest.raises(RuleSetMissing) as exc:
        RuleBook([]).resolve("sh_main", date(2024, 1, 2))
    assert exc.value.code == "RULE_SET_MISSING"

    with pytest.raises(RuleSetMissing):
        BOOK.resolve("sh_main", date(2004, 12, 31))

    expired = replace(BOOK.resolve("sh_main", date(2024, 1, 2)), effective_to=date(2024, 6, 30))
    with pytest.raises(RuleSetMissing):
        RuleBook([expired]).resolve("sh_main", date(2024, 7, 1))


def test_classify_board_and_market():
    assert classify_board("600000.SH") == "sh_main"
    assert classify_board("000001.SZ") == "sz_main"
    assert classify_board("300001.SZ") == "gem"
    assert classify_board("301001.SZ") == "gem"
    assert classify_board("688001.SH") == "star"
    assert classify_board("830799.BJ") == "bse"
    assert classify_board("600000.SH", is_st=True) == "st"
    assert market_of("600000.SH") == "SH"
    with pytest.raises(ValueError):
        classify_board("00700.HK")


def test_rule_book_hash_tracks_timeline_changes():
    tweaked = RuleBook(
        replace(rule, price_limit_pct=Decimal("0.15")) if rule.board == "gem" else rule
        for rule in _latest_rules()
    )
    assert BOOK.hash != tweaked.hash
    assert BOOK.hash == default_rule_book().hash


def _latest_rules():
    return [BOOK.resolve(board, date(2024, 1, 2)) for board in BOOK.boards]


class _Cursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, sql, params=()):
        self.conn.sql.append(sql)

    def fetchall(self):
        return self.conn.rows

    def fetchone(self):
        return self.conn.rows[0] if self.conn.rows else None


class _Conn:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.sql = []

    def cursor(self):
        return _Cursor(self)


def test_load_rule_book_from_rows_and_empty_guard():
    row = (
        "sh_main",
        date(2023, 8, 28),
        None,
        Decimal("0.10"),
        Decimal("0.0003"),
        Decimal("5"),
        Decimal("0.0005"),
        Decimal("0.00001"),
        100,
        1,
        Decimal("0.1"),
        Decimal("0.05"),
        Decimal("0.02"),
        True,
    )
    book = load_rule_book(_Conn([row]))
    assert book.resolve("sh_main", date(2024, 1, 2)).stamp_tax_rate == Decimal("0.0005")

    with pytest.raises(RuleSetMissing):
        load_rule_book(_Conn())


def test_resolve_rule_queries_by_date():
    row = (
        "gem",
        date(2020, 8, 24),
        None,
        Decimal("0.20"),
        Decimal("0.0003"),
        Decimal("5"),
        Decimal("0.001"),
        Decimal("0"),
        100,
        1,
        Decimal("0.1"),
        Decimal("0.05"),
        Decimal("0.02"),
        True,
    )
    conn = _Conn([row])
    rule = resolve_rule(conn, board="gem", trade_date=date(2024, 1, 2))
    assert rule.board == "gem"
    assert "effective_from <= %s" in conn.sql[0]
