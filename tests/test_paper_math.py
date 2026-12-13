from decimal import Decimal

import pytest

from app.services.paper_math import (
    BuyFill,
    OrderRejected,
    average_price,
    buy_for_amount,
    buy_quantity,
    format_eur,
    market_value,
    percent,
    round_down_step,
    round_eur,
    sell,
    worst_freshness,
)

D = Decimal
FEE = D("0.001")  # PAPER_FEE_PERCENT=0.1
MIN = D("10")
STEP = D("0.00001")


@pytest.mark.parametrize(
    ("raw", "step", "expected"),
    [
        ("0.123456", "0.001", "0.123"),
        ("0.0199800199", "0.00001", "0.01998"),
        ("5.99", "1", "5"),
        ("0.00000001", "0.00000001", "0.00000001"),
        ("0.000000009", "0.00000001", "0E-8"),
    ],
)
def test_round_down_step(raw, step, expected):
    assert round_down_step(D(raw), D(step)) == D(expected)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("0.999", "1.00"), ("1.2345", "1.23"), ("0.005", "0.01"), ("0.0049", "0.00")],
)
def test_round_eur_is_half_up_to_the_cent(value, expected):
    assert str(round_eur(D(value))) == expected


def test_format_eur_is_serbian_style():
    assert format_eur(D("10")) == "10,00"
    assert format_eur(D("10000")) == "10.000,00"


def test_buy_for_amount_includes_the_fee():
    fill = buy_for_amount(D("1000"), D("50000"), FEE, STEP, MIN, available_cash=D("10000"))

    # 1000 / (50000 × 1.001) = 0.019980..., rounded down to the 0.00001 step.
    assert fill == BuyFill(
        quantity=D("0.01998"), notional=D("999.00"), fee=D("1.00"), total=D("999.00") + D("1.00")
    )
    assert fill.total <= D("1000")


def test_buy_for_whole_balance_drops_one_step_when_rounding_goes_over():
    # Found by search: rounding the value and then the fee up ends 1 cent over the balance.
    price, amount, step = D("87.39"), D("1106.10"), D("0.00000001")
    first = round_down_step(amount / (price * (1 + FEE)), step)
    assert buy_quantity(first, price, FEE, step, MIN, available_cash=D("2000")).total > amount

    fill = buy_for_amount(amount, price, FEE, step, MIN, available_cash=amount)

    assert fill.quantity < first
    assert fill.total <= amount
    # The largest quantity that fits: one step more is over the balance again.
    with pytest.raises(OrderRejected):
        buy_quantity(fill.quantity + step, price, FEE, step, MIN, available_cash=amount)


def test_buy_for_more_than_the_balance_is_insufficient_funds():
    with pytest.raises(OrderRejected) as exc:
        buy_for_amount(D("20000"), D("50000"), FEE, STEP, MIN, available_cash=D("10000"))

    assert (exc.value.status_code, exc.value.detail) == (400, "Nedovoljno sredstava")


def test_buy_below_minimum():
    with pytest.raises(OrderRejected) as exc:
        buy_for_amount(D("5"), D("50000"), FEE, STEP, MIN, available_cash=D("10000"))

    assert (exc.value.status_code, exc.value.detail) == (400, "Najmanji nalog je 10,00 EUR")


def test_buy_amount_below_one_step_is_422():
    with pytest.raises(OrderRejected) as exc:
        buy_for_amount(D("0.01"), D("50000"), FEE, STEP, MIN, available_cash=D("10000"))

    assert exc.value.status_code == 422


def test_buy_quantity_puts_the_fee_on_top():
    fill = buy_quantity(D("0.010009"), D("50000"), FEE, STEP, MIN, available_cash=D("10000"))

    assert fill == BuyFill(
        quantity=D("0.01000"), notional=D("500.00"), fee=D("0.50"), total=D("500.50")
    )


def test_buy_quantity_without_enough_cash():
    with pytest.raises(OrderRejected) as exc:
        buy_quantity(D("0.2"), D("50000"), FEE, STEP, MIN, available_cash=D("10000"))

    assert (exc.value.status_code, exc.value.detail) == (400, "Nedovoljno sredstava")


def test_partial_sell_realizes_the_proportional_cost():
    fill = sell(
        D("0.01"),
        D("60000"),
        FEE,
        STEP,
        MIN,
        available_quantity=D("0.01998"),
        position_quantity=D("0.01998"),
        cost_basis=D("1000.00"),
    )

    assert (fill.notional, fill.fee, fill.proceeds) == (D("600.00"), D("0.60"), D("599.40"))
    # 1000 × 0.01 / 0.01998 = 500.5005... -> 500.50
    assert fill.cost_sold == D("500.50")
    assert fill.realized_pnl == D("98.90")


def test_full_sell_takes_the_whole_cost_basis():
    fill = sell(
        None,
        D("49900"),
        FEE,
        STEP,
        MIN,
        available_quantity=D("0.01998"),
        position_quantity=D("0.01998"),
        cost_basis=D("1000.00"),
    )

    assert fill.quantity == D("0.01998")
    assert fill.cost_sold == D("1000.00")
    # 997.00 - 1.00 fee - 1000.00 cost
    assert fill.realized_pnl == D("-4.00")


def test_selling_the_rest_below_minimum_is_allowed():
    def sell_dust(quantity):
        return sell(
            quantity,
            D("50000"),
            FEE,
            STEP,
            MIN,
            available_quantity=D("0.00010"),
            position_quantity=D("0.00010"),
            cost_basis=D("5.01"),
        )

    assert sell_dust(None).notional == D("5.00")
    assert sell_dust(D("0.0001")).notional == D("5.00")
    with pytest.raises(OrderRejected) as exc:
        sell_dust(D("0.00005"))
    assert exc.value.detail == "Najmanji nalog je 10,00 EUR"


def test_selling_more_than_available_is_insufficient_quantity():
    with pytest.raises(OrderRejected) as exc:
        sell(
            D("1"),
            D("50000"),
            FEE,
            STEP,
            MIN,
            available_quantity=D("0.01"),
            position_quantity=D("0.01"),
            cost_basis=D("500.50"),
        )

    assert (exc.value.status_code, exc.value.detail) == (400, "Nedovoljna količina")


def test_sell_quantity_below_one_step_is_422():
    with pytest.raises(OrderRejected) as exc:
        sell(
            D("0.000001"),
            D("50000"),
            FEE,
            STEP,
            MIN,
            available_quantity=D("0.01"),
            position_quantity=D("0.01"),
            cost_basis=D("500.50"),
        )

    assert exc.value.status_code == 422


def test_average_price_after_two_buys():
    # 0.01 at 50000 (500.50 with fee) and 0.01 at 60000 (600.60 with fee).
    assert average_price(D("1101.10"), D("0.02")) == D("55055.00000000")


def test_market_value_is_none_without_a_price():
    assert market_value(D("0.01"), None) is None
    assert market_value(D("0.01998"), D("49900")) == D("997.00")


def test_percent():
    assert percent(D("-4.00"), D("1000.00")) == D("-0.40")
    assert percent(None, D("1000")) is None


def test_worst_freshness():
    assert worst_freshness([]) == "live"
    assert worst_freshness(["live", "stale"]) == "stale"
    assert worst_freshness(["stale", "no_data", "live"]) == "no_data"
