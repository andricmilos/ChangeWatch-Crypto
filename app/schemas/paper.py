from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from fastapi import HTTPException
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.api.dependencies import normalize_symbol
from app.config import get_settings
from app.schemas.market import FRESHNESS_DESCRIPTION

Side = Literal["buy", "sell"]
PriceSource = Literal["ask", "bid", "last", "limit"]
Freshness = Literal["live", "stale", "no_data"]
LimitOrderStatus = Literal["open", "filled", "cancelled"]
OrderType = Literal["market", "limit", "stop_loss", "take_profit"]
MAX_ORDER_VALUE = Decimal("1000000000")
MAX_REASON_LENGTH = 200
PRICE_SOURCE_DESCRIPTION = (
    "ask for a buy, bid for a sell; last when the pair has no bid/ask; limit for a limit order."
)

# allow_inf_nan is off by default for Decimal, so "NaN" and "Infinity" are rejected too.
AmountEur = Annotated[
    Decimal,
    Field(
        gt=0,
        le=MAX_ORDER_VALUE,
        decimal_places=2,
        description="EUR to spend, fee included; at most 2 decimals.",
        examples=["250.00"],
    ),
]
Quantity = Annotated[
    Decimal,
    Field(
        gt=0,
        le=MAX_ORDER_VALUE,
        decimal_places=8,
        description="Quantity of the base asset; at most 8 decimals, rounded down to the step.",
        examples=["0.0035"],
    ),
]


def check_reason(value: str | None) -> str | None:
    """Trims like the other notes; an empty reason is stored as None."""
    if value is None:
        return None
    text = value.strip()
    if len(text) > MAX_REASON_LENGTH:
        raise ValueError(f"Reason must be at most {MAX_REASON_LENGTH} characters")
    return text or None


# The length is checked after stripping, so max_length is not set on the Field itself.
Reason = Annotated[
    str | None,
    AfterValidator(check_reason),
    Field(
        description=f"Why, in your own words; at most {MAX_REASON_LENGTH} characters after "
        "trimming; empty or null means none.",
        examples=["Buying the dip after the news"],
    ),
]


class VirtualModel(BaseModel):
    """Every paper response says it is virtual, so it is never mistaken for a real trade."""

    virtual: Literal[True] = Field(
        default=True, description="Always true: made-up money, nothing is sent to the exchange."
    )


class MarketOrderIn(BaseModel):
    symbol: str = Field(
        description="Supported pair; btceur, BTC-EUR and BTC/EUR are accepted too.",
        examples=["BTCEUR"],
    )
    side: Side = Field(description="buy or sell.", examples=["buy"])
    amount_eur: AmountEur | None = Field(
        default=None, description="Buy only: EUR to spend, fee included."
    )
    quantity: Quantity | None = Field(
        default=None, description="Quantity to buy (fee on top) or to sell."
    )
    all: bool = Field(default=False, description="Sell only: sell the whole available quantity.")
    reason: Reason = None

    @field_validator("symbol")
    @classmethod
    def symbol_in_allowlist(cls, value: str) -> str:
        # normalize_symbol raises a 404 meant for paths; in a request body it must be a 422.
        try:
            return normalize_symbol(value, get_settings().supported_symbols)
        except HTTPException as exc:
            raise ValueError(f"Unsupported symbol: {value}") from exc

    @model_validator(mode="after")
    def one_size_per_side(self) -> Self:
        if self.side == "buy":
            if self.all:
                raise ValueError("all is only for a sell")
            if (self.amount_eur is None) == (self.quantity is None):
                raise ValueError("A buy needs exactly one of amount_eur and quantity")
        else:
            if self.amount_eur is not None:
                raise ValueError("amount_eur is only for a buy")
            if self.all == (self.quantity is not None):
                raise ValueError("A sell needs exactly one of quantity and all")
        return self


class LimitOrderIn(MarketOrderIn):
    """A market order's body plus the price at which it is executed (SPEC 17.9)."""

    limit_price: Decimal = Field(
        gt=0,
        le=MAX_ORDER_VALUE,
        decimal_places=8,
        description="Buy when the ask falls to it, sell when the bid rises to it; at most the "
        "pair's price decimals.",
        examples=["65000"],
    )


ExitPrice = Annotated[
    Decimal | None,
    Field(
        gt=0,
        le=MAX_ORDER_VALUE,
        decimal_places=8,
        description="EUR price; at most the pair's price decimals; null removes the level.",
    ),
]


class ExitsIn(BaseModel):
    """Both levels of a position at once (SPEC 17.9a); a missing or null one is removed."""

    stop_loss: ExitPrice = Field(
        default=None,
        description="Sell everything when the bid falls to it or below; below the current bid.",
        examples=["45000"],
    )
    take_profit: ExitPrice = Field(
        default=None,
        description="Sell everything when the bid rises to it or above; above the current bid.",
        examples=["60000"],
    )


class TradeReasonIn(BaseModel):
    reason: Reason


class ResetIn(BaseModel):
    confirm: Literal[True] = Field(
        description="Must be true; positions and the whole history are deleted.",
        examples=[True],
    )


class PaperConfig(VirtualModel):
    enabled: bool = Field(description="False when PAPER_TRADING_ENABLED=false.", examples=[True])
    starting_balance: Decimal = Field(description="EUR after a reset.", examples=["10000"])
    fee_percent: Decimal = Field(
        description="Approximate fee in percent of the trade value.", examples=["0.1"]
    )
    min_order_eur: Decimal = Field(description="Smallest trade value in EUR.", examples=["10"])


class TradeOut(VirtualModel):
    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="Trade id.", examples=[12])
    symbol: str = Field(description="Pair in Binance format.", examples=["BTCEUR"])
    side: Side = Field(description="buy or sell.", examples=["buy"])
    order_type: OrderType = Field(
        description="market, limit, or stop_loss / take_profit for an exit level's sell.",
        examples=["market"],
    )
    quantity: Decimal = Field(description="Executed quantity.", examples=["0.00345"])
    price: Decimal = Field(description="Execution price in EUR.", examples=["72310.00"])
    price_source: PriceSource = Field(description=PRICE_SOURCE_DESCRIPTION, examples=["ask"])
    notional: Decimal = Field(description="quantity × price, in EUR.", examples=["249.47"])
    fee: Decimal = Field(description="Fee in EUR.", examples=["0.25"])
    cash_change: Decimal = Field(
        description="Change of the cash balance: negative for a buy.", examples=["-249.72"]
    )
    realized_pnl: Decimal | None = Field(
        description="Sell only: proceeds minus the cost of the sold quantity.", examples=[None]
    )
    cash_after: Decimal = Field(description="Cash balance after the trade.", examples=["9750.28"])
    reason: str | None = Field(
        default=None,
        description="Why the trade was made; Stop-loss or Take-profit for an exit level's "
        "sell; null when none.",
        examples=["Buying the dip after the news"],
    )
    executed_at: datetime = Field(
        description="When the trade was executed.", examples=["2026-12-13T10:15:00Z"]
    )


class OrderPreview(VirtualModel):
    """What a market order would do right now; nothing is executed or stored."""

    symbol: str = Field(description="Pair in Binance format.", examples=["BTCEUR"])
    side: Side = Field(description="buy or sell.", examples=["buy"])
    quantity: Decimal = Field(description="Quantity that would be traded.", examples=["0.00345"])
    price: Decimal = Field(description="Current execution price in EUR.", examples=["72310.00"])
    price_source: PriceSource = Field(description=PRICE_SOURCE_DESCRIPTION, examples=["ask"])
    notional: Decimal = Field(description="quantity × price, in EUR.", examples=["249.47"])
    fee: Decimal = Field(description="Fee in EUR.", examples=["0.25"])
    cash_change: Decimal = Field(
        description="Change of the cash balance: negative for a buy.", examples=["-249.72"]
    )
    realized_pnl: Decimal | None = Field(
        description="Sell only: proceeds minus the cost of the sold quantity.", examples=[None]
    )
    cash_after: Decimal = Field(description="Cash balance afterwards.", examples=["9750.28"])
    spread_percent: Decimal | None = Field(
        description="Spread of the pair relative to the mid price, in percent (3 decimals); "
        "null without bid/ask.",
        examples=["0.014"],
    )
    high_spread: bool | None = Field(
        description="True when the spread is above SPREAD_WARNING_PERCENT; null without bid/ask.",
        examples=[False],
    )


class PositionView(VirtualModel):
    symbol: str = Field(description="Pair in Binance format.", examples=["BTCEUR"])
    quantity: Decimal = Field(description="Quantity held.", examples=["0.00345"])
    reserved_quantity: Decimal = Field(
        description="Quantity held for open sell limit orders.", examples=["0"]
    )
    avg_price: Decimal = Field(
        description="cost_basis / quantity, buy fees included; 8 decimals.",
        examples=["72382.60869565"],
    )
    cost_basis: Decimal = Field(description="EUR paid, buy fees included.", examples=["249.72"])
    stop_loss_price: Decimal | None = Field(
        default=None,
        description="The whole position is sold when the bid falls to it; null when not set.",
        examples=["65000"],
    )
    take_profit_price: Decimal | None = Field(
        default=None,
        description="The whole position is sold when the bid rises to it; null when not set.",
        examples=[None],
    )
    price: Decimal | None = Field(
        description="Current sell price, the last known one when freshness is stale; null "
        "when the pair has no price.",
        examples=["72200.00"],
    )
    price_source: Literal["bid", "last"] | None = Field(
        description="bid, or last when the pair has no bid.", examples=["bid"]
    )
    market_value: Decimal | None = Field(
        description="quantity × price, in EUR.", examples=["249.09"]
    )
    unrealized_pnl: Decimal | None = Field(
        description="market_value - cost_basis; the fee of a future sell is not subtracted.",
        examples=["-0.63"],
    )
    unrealized_pnl_percent: Decimal | None = Field(
        description="unrealized_pnl in percent of cost_basis.", examples=["-0.25"]
    )
    freshness: Freshness = Field(description=FRESHNESS_DESCRIPTION, examples=["live"])


class AccountView(VirtualModel):
    cash_balance: Decimal = Field(description="Cash in EUR.", examples=["9750.28"])
    reserved_cash: Decimal = Field(
        description="Cash held for open buy limit orders.", examples=["0.00"]
    )
    available_cash: Decimal = Field(
        description="cash_balance - reserved_cash.", examples=["9750.28"]
    )
    positions_value: Decimal | None = Field(
        description="Positions at the sell price (the last known one when stale); null when "
        "a pair has no price at all.",
        examples=["249.10"],
    )
    equity: Decimal | None = Field(
        description="cash_balance + positions_value; null when a pair has no price.",
        examples=["9999.38"],
    )
    total_pnl: Decimal | None = Field(description="equity - starting_balance.", examples=["-0.62"])
    total_pnl_percent: Decimal | None = Field(
        description="total_pnl in percent of starting_balance.", examples=["-0.01"]
    )
    realized_pnl: Decimal = Field(
        description="Sum of realized results since the last reset.", examples=["0.00"]
    )
    unrealized_pnl: Decimal | None = Field(
        description="Sum of the positions' unrealized results.", examples=["-0.62"]
    )
    starting_balance: Decimal = Field(description="EUR at the last reset.", examples=["10000"])
    reset_at: datetime | None = Field(
        description="When the account was last reset; null if never.", examples=[None]
    )
    freshness: Freshness = Field(
        description="Worst freshness of the positions' prices; live without positions. "
        + FRESHNESS_DESCRIPTION,
        examples=["live"],
    )
    complete: bool = Field(
        description="False when a held pair has no price at all; the totals are then null.",
        examples=[True],
    )
    positions: list[PositionView] = Field(description="Every open position, valued.")


class MarketOrderResult(VirtualModel):
    trade: TradeOut
    account: AccountView


class LimitOrderOut(VirtualModel):
    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="Limit order id.", examples=[7])
    symbol: str = Field(description="Pair in Binance format.", examples=["BTCEUR"])
    side: Side = Field(description="buy or sell.", examples=["buy"])
    limit_price: Decimal = Field(description="Execution price in EUR.", examples=["65000"])
    quantity: Decimal = Field(description="Quantity to trade.", examples=["0.00384"])
    notional: Decimal = Field(description="quantity × limit_price, in EUR.", examples=["249.60"])
    fee: Decimal = Field(description="Fee in EUR, fixed when placed.", examples=["0.25"])
    reserved_eur: Decimal = Field(
        description="Cash held while a buy is open (notional + fee); 0 for a sell.",
        examples=["249.85"],
    )
    status: LimitOrderStatus = Field(description="open, filled or cancelled.", examples=["open"])
    created_at: datetime = Field(
        description="When it was placed.", examples=["2026-12-13T10:15:00Z"]
    )
    filled_at: datetime | None = Field(description="When it was executed.", examples=[None])
    cancelled_at: datetime | None = Field(description="When it was cancelled.", examples=[None])
    trade_id: int | None = Field(description="The trade it produced, once filled.", examples=[None])
    reason: str | None = Field(
        default=None,
        description="Why it was placed; moves to the trade on the fill; null when none.",
        examples=[None],
    )


class LimitOrderResult(VirtualModel):
    order: LimitOrderOut
    account: AccountView


class LimitOrderList(VirtualModel):
    items: list[LimitOrderOut]


class PositionList(VirtualModel):
    items: list[PositionView]


class TradeList(VirtualModel):
    items: list[TradeOut]


class EquityPoint(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    time_ms: int = Field(description="UTC milliseconds.", examples=[1765620900000])
    equity_eur: Decimal = Field(description="Cash plus positions, in EUR.", examples=["9999.38"])
    cash_eur: Decimal = Field(description="Cash balance in EUR.", examples=["9750.28"])


class EquityList(VirtualModel):
    items: list[EquityPoint]


class SellHighlight(BaseModel):
    symbol: str = Field(description="Pair in Binance format.", examples=["BTCEUR"])
    realized_pnl: Decimal = Field(
        description="Proceeds minus the cost of the sold quantity, in EUR.", examples=["12.40"]
    )
    executed_at: datetime = Field(
        description="When the sell was executed.", examples=["2026-12-13T10:15:00Z"]
    )


class MostTraded(BaseModel):
    symbol: str = Field(description="Pair in Binance format.", examples=["BTCEUR"])
    trades: int = Field(description="Executed trades of the pair.", examples=[7])


class TradeStats(VirtualModel):
    trades: int = Field(description="Executed trades.", examples=[12])
    buys: int = Field(description="Executed buys.", examples=[7])
    sells: int = Field(description="Executed sells.", examples=[5])
    fees_eur: Decimal = Field(description="Fees paid, in EUR.", examples=["3.12"])
    realized_pnl_eur: Decimal = Field(
        description="Sum of the sells' realized results, in EUR.", examples=["41.80"]
    )
    win_rate_percent: Decimal | None = Field(
        description="Sells with realized_pnl > 0 out of all sells, to 1 decimal; null without "
        "sells (never 0).",
        examples=["60.0"],
    )
    best_sell: SellHighlight | None = Field(description="Sell with the highest realized_pnl.")
    worst_sell: SellHighlight | None = Field(description="Sell with the lowest realized_pnl.")
    most_traded: MostTraded | None = Field(
        description="Pair with the most trades; ties go to the first pair alphabetically."
    )
