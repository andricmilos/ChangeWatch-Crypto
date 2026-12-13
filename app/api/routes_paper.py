from collections.abc import Awaitable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.dependencies import get_paper_service, normalize_symbol
from app.api.rate_limit import write_limiter
from app.api.routes_alerts import MAX_TIME_MS
from app.schemas.error import RATE_LIMITED, UNKNOWN_SYMBOL, error_response, validation_or_error
from app.schemas.paper import (
    AccountView,
    EquityList,
    EquityPoint,
    MarketOrderIn,
    MarketOrderResult,
    OrderPreview,
    PaperConfig,
    PositionList,
    ResetIn,
    TradeList,
    TradeOut,
)
from app.services.paper_math import OrderRejected
from app.services.paper_trading_service import (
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


def to_request(payload: MarketOrderIn) -> OrderRequest:
    return OrderRequest(
        symbol=payload.symbol,
        side=payload.side,
        amount_eur=payload.amount_eur,
        quantity=payload.quantity,
        all=payload.all,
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


@router.post(
    "/reset",
    response_model=AccountView,
    dependencies=WriteGuards,
    summary="Reset the virtual account",
    description=(
        'Needs {"confirm": true}. Sets the cash back to PAPER_STARTING_BALANCE and deletes '
        "every position, trade and equity snapshot. The account is shared by every visitor. "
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
