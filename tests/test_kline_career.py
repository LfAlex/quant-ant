from decimal import Decimal, localcontext

from quant.kline_career import CAREER_INITIAL_BALANCE, settle_career


def test_career_compounds_finished_session_returns() -> None:
    with localcontext() as context:
        context.prec = 6
        first = settle_career(Decimal("10000"), Decimal("10"))
    second = settle_career(first.balance_after, Decimal("10"))

    assert first.settled_balance == Decimal("11000.000000000000")
    assert second.settled_balance == Decimal("12100.000000000000")
    assert first.reset_reason is None
    assert not first.is_loss


def test_career_zero_and_negative_returns_have_distinct_loss_accounting() -> None:
    flat = settle_career(Decimal("10000"), Decimal("0"))
    loss = settle_career(Decimal("10000"), Decimal("-12.5"))

    assert flat.balance_after == Decimal("10000.000000000000")
    assert not flat.is_loss
    assert loss.balance_after == Decimal("8750.000000000000")
    assert loss.is_loss


def test_career_total_loss_and_bankruptcy_boundary() -> None:
    total_loss = settle_career(Decimal("10000"), Decimal("-100"))
    exact_threshold = settle_career(Decimal("1000"), Decimal("0"))
    below_threshold = settle_career(Decimal("999.999999"), Decimal("0"))

    assert total_loss.settled_balance == 0
    assert total_loss.reset_reason == "bankruptcy"
    assert total_loss.balance_after == CAREER_INITIAL_BALANCE
    assert exact_threshold.reset_reason is None
    assert below_threshold.reset_reason == "bankruptcy"


def test_career_windfall_includes_exact_one_billion() -> None:
    below = settle_career(Decimal("999999999.999999"), Decimal("0"))
    exact = settle_career(Decimal("1000000000"), Decimal("0"))

    assert below.reset_reason is None
    assert exact.reset_reason == "windfall"
    assert exact.balance_after == CAREER_INITIAL_BALANCE
    assert not exact.is_loss
