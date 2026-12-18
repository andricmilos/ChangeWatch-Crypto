from collections.abc import Awaitable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.dependencies import get_paper_service, normalize_symbol
from app.api.rate_limit import write_limiter
from app.api.routes_alerts import MAX_TIME_MS
from app.schemas.error import RATE_LIMITED, UNKNOWN_SYMBOL, error_response, validation_or_error
from app.schemas.paper import (
    AccountView,
    EquityList,
    EquityPoint,
    ExitsIn,
    LimitOrderIn,
    LimitOrderList,
    LimitOrderOut,
    LimitOrderResult,
    MarketOrderIn,
    MarketOrderResult,
    OrderPreview,
    PaperConfig,
    PositionList,
    PositionView,
    ResetIn,
    TradeList,
    TradeOut,
    TradeReasonIn,
    TradeStats,
)
from app.services.paper_math import OrderRejected
from app.services.paper_trading_service import (
    LIMIT_ORDER_NOT_FOUND,
    LIMIT_ORDER_NOT_OPEN,
    MAX_OPEN_LIMIT_ORDERS,
    TRADE_NOT_FOUND,
    TRADING_DISABLED,
    OrderRequest,
    PaperTradingService,
)

router = APIRouter(prefix="/api/paper", tags=["paper"])

PaperService = Annotated[PaperTradingService, Depends(get_paper_service)]

TRADING_FORBIDDEN = error_response("PAPER_TRADING_ENABLED=false on this server.", TRADING_DISABLED)
ORDER_ERRORS: dict[int | str, dict[str, Any]] = {
    400: error_response(
        "Not enough cash or quantity, no position, or below the minimum order.",
        "Nedovoljno sredstava",
    ),
    403: TRADING_FORBIDDEN,
    422: validation_or_error(
        "Unsupported pair, unknown side, missing or conflicting amount_eur/quantity/all, "
        "a value <= 0, too many decimals, or a quantity that rounds down to 0."
    ),
    429: RATE_LIMITED,
    503: error_response(
        "The pair's price is not live; the order was not executed.",
        "Podaci za BTCEUR nisu sveži – nalog nije izvršen",
    ),
}
LIMIT_ORDER_ERRORS: dict[int | str, dict[str, Any]] = {
    **ORDER_ERRORS,
    400: error_response(
        "Not enough cash or quantity, no position, below the minimum order, or already "
        f"{MAX_OPEN_LIMIT_ORDERS} open limit orders.",
        "Nedovoljno sredstava",
    ),
    422: validation_or_error(
        "As for a market order, plus a limit_price <= 0, with more decimals than the pair's "
        "prices, or one the market has already reached (use a market order then)."
    ),
}
VIRTUAL_NOTE = "VIRTUAL: made-up EUR, nothing is sent to the exchange."
TimeMs = Annotated[
    int | None,
    Query(ge=0, le=MAX_TIME_MS, description="UTC milliseconds, inclusive."),
]


def require_trading_enabled(service: PaperService) -> None:
    if not service.settings.paper_trading_enabled:
        raise HTTPException(status_code=403, detail=TRADING_DISABLED)


# The 403 check runs first, so requests to a disabled server do not use up the rate limit.
WriteGuards = [Depends(require_trading_enabled), Depends(write_limiter)]


async def run[T](action: Awaitable[T]) -> T:
    """Turns a refused order into its HTTP error; anything else stays a 500."""
    try:
        return await action
    except OrderRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def to_request(payload: MarketOrderIn | LimitOrderIn) -> OrderRequest:
    return OrderRequest(
        symbol=payload.symbol,
        side=payload.side,
        amount_eur=payload.amount_eur,
        quantity=payload.quantity,
        all=payload.all,
        reason=payload.reason,
    )


@router.get(
    "/config",
    response_model=PaperConfig,
    summary="Virtual trading settings",
    description=f"Whether trading is enabled, starting balance, fee and minimum. {VIRTUAL_NOTE}",
)
async def paper_config(service: PaperService) -> PaperConfig:
    return service.config()


@router.get(
    "/account",
    response_model=AccountView,
    summary="The virtual account",
    description=(
        "Cash, every position and the totals, valued at the current sell price. A pair "
        "without live data is valued at its last known price and marked stale; a pair "
        "without any price has null values (never 0) and the totals are null with "
        f"complete=false. {VIRTUAL_NOTE}"
    ),
)
async def get_account(service: PaperService) -> AccountView:
    return await service.account()


@router.get(
    "/positions",
    response_model=PositionList,
    summary="Open virtual positions",
    description=f"One entry per held pair, in allowlist order. {VIRTUAL_NOTE}",
)
async def get_positions(service: PaperService) -> PositionList:
    return PositionList(items=await service.positions())


@router.put(
    "/positions/{symbol}/exits",
    response_model=PositionView,
    dependencies=WriteGuards,
    summary="Set a virtual position's stop-loss and take-profit",
    description=(
        'Replaces both levels: {"stop_loss": ..., "take_profit": ...}; null or a missing key '
        "removes that level. stop_loss must be below and take_profit above the current bid "
        "(last when the pair has no bid/ask). When the bid falls to the stop-loss or rises to "
        "the take-profit, the open sell limit orders of the pair are cancelled and the whole "
        "position is sold at the bid, once; the trade has order_type stop_loss or take_profit. "
        "A stale price never triggers it. The levels go away with the position. Every browser "
        f"receives paper_account_updated. {VIRTUAL_NOTE}"
    ),
    responses={
        403: TRADING_FORBIDDEN,
        404: error_response(
            "Unsupported pair, or no open position of it.", "Nema otvorene pozicije za BTCEUR"
        ),
        422: validation_or_error(
            "A level <= 0 or with more decimals than the pair's prices, a stop-loss not below "
            "or a take-profit not above the current bid."
        ),
        429: RATE_LIMITED,
        503: error_response(
            "The pair's price is not live, so the levels cannot be checked.",
            "Podaci za BTCEUR nisu sveži – nalog nije izvršen",
        ),
    },
)
async def set_position_exits(symbol: str, payload: ExitsIn, service: PaperService) -> PositionView:
    normalized = normalize_symbol(symbol, service.settings.supported_symbols)
    return await run(service.set_exits(normalized, payload.stop_loss, payload.take_profit))


@router.post(
    "/orders/market",
    response_model=MarketOrderResult,
    status_code=201,
    dependencies=WriteGuards,
    summary="Place a virtual market order",
    description=(
        'Buy with {"amount_eur"} (fee included) or {"quantity"} (fee on top) at the ask; '
        'sell {"quantity"} or {"all": true} at the bid (last when a pair has no bid/ask). '
        "Executed at once at the server's live price, never at a price sent by the browser. "
        "Every browser receives paper_trade and paper_account_updated messages. "
        f"{VIRTUAL_NOTE}"
    ),
    responses=ORDER_ERRORS,
)
async def place_market_order(payload: MarketOrderIn, service: PaperService) -> MarketOrderResult:
    return await run(service.execute(to_request(payload)))


@router.post(
    "/preview",
    response_model=OrderPreview,
    dependencies=WriteGuards,
    summary="Preview a virtual market order",
    description=(
        "Same body and checks as POST /api/paper/orders/market; returns the price, its "
        "source, quantity, fee and total the order would have right now, without executing "
        f"or storing anything. {VIRTUAL_NOTE}"
    ),
    responses=ORDER_ERRORS,
)
async def preview_market_order(payload: MarketOrderIn, service: PaperService) -> OrderPreview:
    return await run(service.preview(to_request(payload)))


@router.get(
    "/limit-orders",
    response_model=LimitOrderList,
    summary="Virtual limit orders",
    description=(
        "Newest first. status=open (the default) lists the orders still waiting for their "
        f"price; all lists every status. {VIRTUAL_NOTE}"
    ),
    responses={
        404: UNKNOWN_SYMBOL,
        422: validation_or_error("Unknown status, or limit outside 1-200."),
    },
)
async def get_limit_orders(
    service: PaperService,
    status: Literal["open", "filled", "cancelled", "all"] = "open",
    symbol: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> LimitOrderList:
    normalized = (
        None if symbol is None else normalize_symbol(symbol, service.settings.supported_symbols)
    )
    orders = await service.limit_orders(None if status == "all" else status, normalized, limit)
    return LimitOrderList(items=[LimitOrderOut.model_validate(order) for order in orders])


@router.post(
    "/limit-orders",
    response_model=LimitOrderResult,
    status_code=201,
    dependencies=WriteGuards,
    summary="Place a virtual limit order",
    description=(
        'A market order\'s body plus "limit_price". A buy fills when the ask falls to the '
        "limit, a sell when the bid rises to it (last when a pair has no bid/ask), always at "
        "the limit price and as a whole. Until then a buy reserves its value plus fee and a "
        "sell its quantity; reserved cash or quantity cannot be used by another order. At "
        f"most {MAX_OPEN_LIMIT_ORDERS} open orders. Every browser receives "
        "paper_limit_order_updated and paper_account_updated messages, and on the fill also "
        f"paper_trade. {VIRTUAL_NOTE}"
    ),
    responses=LIMIT_ORDER_ERRORS,
)
async def place_limit_order(payload: LimitOrderIn, service: PaperService) -> LimitOrderResult:
    return await run(service.place_limit_order(to_request(payload), payload.limit_price))


@router.delete(
    "/limit-orders/{order_id}",
    response_model=LimitOrderResult,
    dependencies=WriteGuards,
    summary="Cancel a virtual limit order",
    description=(
        "Cancels an open limit order and frees its reserved cash or quantity. Every browser "
        f"receives paper_limit_order_updated and paper_account_updated messages. {VIRTUAL_NOTE}"
    ),
    responses={
        403: TRADING_FORBIDDEN,
        404: error_response("No limit order with this id.", LIMIT_ORDER_NOT_FOUND),
        409: error_response("The order is already filled or cancelled.", LIMIT_ORDER_NOT_OPEN),
        422: validation_or_error("The id is not an integer."),
        429: RATE_LIMITED,
    },
)
async def cancel_limit_order(order_id: int, service: PaperService) -> LimitOrderResult:
    return await run(service.cancel_limit_order(order_id))


@router.get(
    "/trades",
    response_model=TradeList,
    summary="Virtual trade history",
    description=(
        "Executed trades since the last reset, newest first. before_id returns the page of "
        f"trades older than that id. {VIRTUAL_NOTE}"
    ),
    responses={
        404: UNKNOWN_SYMBOL,
        422: validation_or_error("limit outside 1-200 or a non-integer before_id."),
    },
)
async def get_trades(
    service: PaperService,
    symbol: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before_id: Annotated[int | None, Query(ge=1)] = None,
) -> TradeList:
    normalized = (
        None if symbol is None else normalize_symbol(symbol, service.settings.supported_symbols)
    )
    trades = await service.trades(normalized, limit, before_id)
    return TradeList(items=[TradeOut.model_validate(trade) for trade in trades])


@router.patch(
    "/trades/{trade_id}",
    response_model=TradeOut,
    dependencies=WriteGuards,
    summary="Change a virtual trade's reason",
    description=(
        'Body {"reason": "..."}; empty or null removes it. Only the reason changes, never the '
        f"quantity, price or amounts. {VIRTUAL_NOTE}"
    ),
    responses={
        403: TRADING_FORBIDDEN,
        404: error_response("No trade with this id.", TRADE_NOT_FOUND),
        422: validation_or_error("The id is not an integer, or the reason is too long."),
        429: RATE_LIMITED,
    },
)
async def set_trade_reason(
    trade_id: int, payload: TradeReasonIn, service: PaperService
) -> TradeOut:
    return await run(service.set_trade_reason(trade_id, payload.reason))


@router.get(
    "/equity",
    response_model=EquityList,
    summary="Virtual account value over time",
    description=(
        "Equity snapshots for the chart, oldest first: one every 5 minutes and one after "
        "every order, kept for 90 days and deleted by a reset. from_ms and to_ms limit the "
        f"period. {VIRTUAL_NOTE}"
    ),
    responses={
        422: validation_or_error("A time is not an integer in range, or from_ms > to_ms."),
    },
)
async def get_equity(
    service: PaperService, from_ms: TimeMs = None, to_ms: TimeMs = None
) -> EquityList:
    if from_ms is not None and to_ms is not None and from_ms > to_ms:
        raise HTTPException(status_code=422, detail="from_ms mora biti manje ili jednako to_ms")
    snapshots = await service.equity_history(from_ms, to_ms)
    return EquityList(items=[EquityPoint.model_validate(s) for s in snapshots])


@router.get(
    "/stats",
    response_model=TradeStats,
    summary="Virtual trading statistics",
    description=(
        "Counts, fees, realized result, win rate and the best and worst sell of the trades "
        "since the last reset; from_ms and to_ms limit the period by execution time. Without "
        f"sells win_rate_percent, best_sell and worst_sell are null, never 0. {VIRTUAL_NOTE}"
    ),
    responses={
        422: validation_or_error("A time is not an integer in range, or from_ms > to_ms."),
    },
)
async def get_stats(
    service: PaperService, from_ms: TimeMs = None, to_ms: TimeMs = None
) -> TradeStats:
    if from_ms is not None and to_ms is not None and from_ms > to_ms:
        raise HTTPException(status_code=422, detail="from_ms mora biti manje ili jednako to_ms")
    return await service.trade_stats(from_ms, to_ms)


@router.post(
    "/reset",
    response_model=AccountView,
    dependencies=WriteGuards,
    summary="Reset the virtual account",
    description=(
        'Needs {"confirm": true}. Sets the cash back to PAPER_STARTING_BALANCE, cancels every '
        "open limit order and deletes every position, trade and equity snapshot. The account "
        "is shared by every visitor. "
        f"Every browser receives paper_reset and paper_account_updated messages. {VIRTUAL_NOTE}"
    ),
    responses={
        403: TRADING_FORBIDDEN,
        422: validation_or_error("Missing body or confirm is not true."),
        429: RATE_LIMITED,
    },
)
async def reset_account(payload: ResetIn, service: PaperService) -> AccountView:
    return await run(service.reset())
