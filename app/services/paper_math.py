"""Rules of virtual trading (SPEC 17.4-17.6) as pure functions: no database, no I/O.

Every amount is a Decimal; intermediate results are not rounded, only the values that are
stored or shown (quantity to the step, EUR to the cent).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, localcontext

from app.services.market_data_service import Freshness

EUR_STEP = Decimal("0.01")
# Quantity step while Binance LOT_SIZE is not loaded yet (8 decimals).
DEFAULT_STEP = Decimal("0.00000001")
AVG_PRICE_STEP = Decimal("0.00000001")
# Enough digits that 1e9 divided by a price with 8 decimals is never rounded mid-calculation.
PRECISION = 50
FRESHNESS_RANK = {"live": 0, "stale": 1, "no_data": 2}

AMOUNT_TOO_SMALL = "Iznos je premali za jedan korak količine"
QUANTITY_TOO_SMALL = "Količina je manja od jednog koraka količine"
INSUFFICIENT_FUNDS = "Nedovoljno sredstava"
INSUFFICIENT_QUANTITY = "Nedovoljna količina"
LIMIT_ALREADY_REACHED = "Limit je već dostignut – koristi tržišni nalog"


class OrderRejected(Exception):
    """A rule refused the order; status_code is the HTTP status the API answers with."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class BuyFill:
    quantity: Decimal
    notional: Decimal
    fee: Decimal
    # notional + fee: what the cash balance goes down by.
    total: Decimal


@dataclass(frozen=True)
class SellFill:
    quantity: Decimal
    notional: Decimal
    fee: Decimal
    # notional - fee: what the cash balance goes up by.
    proceeds: Decimal
    # Part of the position's cost basis that leaves with the sold quantity.
    cost_sold: Decimal
    realized_pnl: Decimal


def round_eur(value: Decimal) -> Decimal:
    return value.quantize(EUR_STEP, rounding=ROUND_HALF_UP)


def round_down_step(raw: Decimal, step: Decimal) -> Decimal:
    """floor(raw / step) * step, e.g. 0.123456 with step 0.001 -> 0.123."""
    with localcontext() as context:
        context.prec = PRECISION
        steps = (raw / step).to_integral_value(rounding=ROUND_DOWN)
        return steps * step


def format_eur(value: Decimal) -> str:
    """Serbian style for messages: 10000 -> "10.000,00"."""
    return f"{round_eur(value):,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".")


def below_minimum(min_order: Decimal) -> OrderRejected:
    return OrderRejected(400, f"Najmanji nalog je {format_eur(min_order)} EUR")


def _buy_fill(quantity: Decimal, price: Decimal, fee_rate: Decimal) -> BuyFill:
    notional = round_eur(quantity * price)
    fee = round_eur(notional * fee_rate)
    return BuyFill(quantity=quantity, notional=notional, fee=fee, total=notional + fee)


def buy_for_amount(
    amount: Decimal,
    price: Decimal,
    fee_rate: Decimal,
    step: Decimal,
    min_order: Decimal,
    available_cash: Decimal,
) -> BuyFill:
    """Market buy for an EUR amount that includes the fee (SPEC 17.5)."""
    with localcontext() as context:
        context.prec = PRECISION
        quantity = round_down_step(amount / (price * (1 + fee_rate)), step)
        if quantity <= 0:
            raise OrderRejected(422, AMOUNT_TOO_SMALL)
        while True:
            fill = _buy_fill(quantity, price, fee_rate)
            if fill.notional < min_order:
                raise below_minimum(min_order)
            if fill.total <= available_cash:
                return fill
            # Only a cent of rounding over the balance is fixed by buying one step less;
            # asking for more than the balance is simply not enough money.
            if amount > available_cash:
                raise OrderRejected(400, INSUFFICIENT_FUNDS)
            quantity -= step


def buy_quantity(
    raw_quantity: Decimal,
    price: Decimal,
    fee_rate: Decimal,
    step: Decimal,
    min_order: Decimal,
    available_cash: Decimal,
) -> BuyFill:
    """Market buy of a quantity; the fee comes on top of its value."""
    with localcontext() as context:
        context.prec = PRECISION
        quantity = round_down_step(raw_quantity, step)
        if quantity <= 0:
            raise OrderRejected(422, QUANTITY_TOO_SMALL)
        fill = _buy_fill(quantity, price, fee_rate)
        if fill.notional < min_order:
            raise below_minimum(min_order)
        if fill.total > available_cash:
            raise OrderRejected(400, INSUFFICIENT_FUNDS)
        return fill


def sell(
    raw_quantity: Decimal | None,
    price: Decimal,
    fee_rate: Decimal,
    step: Decimal,
    min_order: Decimal,
    available_quantity: Decimal,
    position_quantity: Decimal,
    cost_basis: Decimal,
) -> SellFill:
    """Market sell of a quantity, or of all available quantity when raw_quantity is None."""
    with localcontext() as context:
        context.prec = PRECISION
        if raw_quantity is None:
            quantity = available_quantity
        else:
            quantity = round_down_step(raw_quantity, step)
            if quantity <= 0:
                raise OrderRejected(422, QUANTITY_TOO_SMALL)
        if quantity <= 0 or quantity > available_quantity:
            raise OrderRejected(400, INSUFFICIENT_QUANTITY)

        notional = round_eur(quantity * price)
        fee = round_eur(notional * fee_rate)
        proceeds = notional - fee
        # Selling the rest is always allowed, so no unsellable "dust" stays behind.
        if notional < min_order and quantity != available_quantity:
            raise below_minimum(min_order)

        cost_sold = cost_of_sold(quantity, position_quantity, cost_basis)
        return SellFill(
            quantity=quantity,
            notional=notional,
            fee=fee,
            proceeds=proceeds,
            cost_sold=cost_sold,
            realized_pnl=proceeds - cost_sold,
        )


def cost_of_sold(quantity: Decimal, position_quantity: Decimal, cost_basis: Decimal) -> Decimal:
    """Part of the cost basis that leaves the position with the sold quantity."""
    if quantity == position_quantity:
        # The whole cost basis, so no cent of rounding is left on a closed position.
        return cost_basis
    with localcontext() as context:
        context.prec = PRECISION
        return round_eur(cost_basis * quantity / position_quantity)


def limit_reached(side: str, limit_price: Decimal, market_price: Decimal) -> bool:
    """A buy limit is reached when the ask falls to it, a sell limit when the bid rises to it."""
    if side == "buy":
        return market_price <= limit_price
    return market_price >= limit_price


def average_price(cost_basis: Decimal, quantity: Decimal) -> Decimal:
    """Average buy price including buy fees, to 8 decimals."""
    with localcontext() as context:
        context.prec = PRECISION
        return (cost_basis / quantity).quantize(AVG_PRICE_STEP, rounding=ROUND_HALF_UP)


def market_value(quantity: Decimal, price: Decimal | None) -> Decimal | None:
    """Value at the sell price; None (never 0) when the pair has no price at all."""
    if price is None:
        return None
    with localcontext() as context:
        context.prec = PRECISION
        return round_eur(quantity * price)


def percent(part: Decimal | None, whole: Decimal) -> Decimal | None:
    if part is None or whole == 0:
        return None
    with localcontext() as context:
        context.prec = PRECISION
        return round_eur(part / whole * 100)


def worst_freshness(freshness: Iterable[Freshness]) -> Freshness:
    """The worst of several (no_data > stale > live); live when there is nothing to judge."""
    return max(freshness, key=FRESHNESS_RANK.__getitem__, default="live")
