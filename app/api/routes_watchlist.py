from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import delete, func, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_connection_manager, get_market_service, normalize_symbol
from app.api.rate_limit import write_limiter
from app.database import get_session
from app.models import WatchlistItem
from app.schemas.error import RATE_LIMITED, error_response, validation_error, validation_or_error
from app.schemas.watchlist import WatchlistCreate, WatchlistItemOut, WatchlistOrder
from app.services.market_data_service import MarketDataService
from app.websocket.manager import ConnectionManager

router = APIRouter(prefix="/api/watchlist", tags=["watchlist"])

Session = Annotated[AsyncSession, Depends(get_session)]
MarketService = Annotated[MarketDataService, Depends(get_market_service)]
Manager = Annotated[ConnectionManager, Depends(get_connection_manager)]
RateLimited = [Depends(write_limiter)]

ORDER_MISMATCH = "Lista mora sadržati tačno sve parove iz watchlist-e"


async def ordered_items(session: AsyncSession) -> list[WatchlistItem]:
    # id breaks ties, so the order is stable even if two rows ever share a position.
    result = await session.scalars(
        select(WatchlistItem).order_by(WatchlistItem.position, WatchlistItem.id)
    )
    return list(result)


@router.get(
    "",
    response_model=list[WatchlistItemOut],
    summary="List the watchlist",
    description="Pairs on the watchlist, in the order the user arranged them.",
)
async def list_watchlist(session: Session) -> list[WatchlistItem]:
    return await ordered_items(session)


@router.post(
    "",
    response_model=WatchlistItemOut,
    status_code=201,
    dependencies=RateLimited,
    summary="Add a pair to the watchlist",
    description="Adds a supported pair at the end. Each pair can be on the watchlist only once.",
    responses={
        409: error_response("The pair is already on the watchlist.", "Par je već u watchlist-i"),
        422: validation_error("Missing or unsupported symbol."),
        429: RATE_LIMITED,
    },
)
async def add_to_watchlist(payload: WatchlistCreate, session: Session) -> WatchlistItem:
    # The position is computed inside the INSERT, so two simultaneous adds cannot both
    # read the same maximum first.
    last_position = select(func.coalesce(func.max(WatchlistItem.position), -1) + 1)
    item = WatchlistItem(symbol=payload.symbol, position=last_position.scalar_subquery())
    session.add(item)
    try:
        await session.commit()
    except IntegrityError as exc:
        # The unique constraint, not a prior SELECT, decides: a check in code could
        # pass for two simultaneous requests, the database never lets both through.
        await session.rollback()
        raise HTTPException(status_code=409, detail="Par je već u watchlist-i") from exc
    return item


@router.put(
    "/order",
    response_model=list[WatchlistItemOut],
    dependencies=RateLimited,
    summary="Reorder the watchlist",
    description=(
        "Saves a new order for the whole watchlist in one transaction. The list must hold "
        "every pair on the watchlist exactly once. Every browser receives a "
        "watchlist_updated message."
    ),
    responses={
        422: validation_or_error(
            "Unsupported or repeated symbol, or the list is not exactly the watchlist."
        ),
        429: RATE_LIMITED,
    },
)
async def reorder_watchlist(
    payload: WatchlistOrder, session: Session, manager: Manager
) -> list[WatchlistItem]:
    items = {item.symbol: item for item in await ordered_items(session)}
    if set(payload.symbols) != set(items):
        raise HTTPException(status_code=422, detail=ORDER_MISMATCH)

    # Rewriting every position also closes any gaps left by deleted pairs.
    for position, symbol in enumerate(payload.symbols):
        items[symbol].position = position
    await session.commit()

    await manager.broadcast({"type": "watchlist_updated", "data": {"symbols": payload.symbols}})
    return [items[symbol] for symbol in payload.symbols]


@router.delete(
    "/{symbol}",
    status_code=204,
    dependencies=RateLimited,
    summary="Remove a pair from the watchlist",
    description=(
        "Removes the pair; the response has no body. The other pairs keep their order "
        "(positions may skip a number, which does not affect it)."
    ),
    responses={
        404: error_response(
            "Unknown symbol, or the pair is not on the watchlist.", "Par nije u watchlist-i"
        ),
        429: RATE_LIMITED,
    },
)
async def remove_from_watchlist(symbol: str, session: Session, service: MarketService) -> Response:
    normalized = normalize_symbol(symbol, service.settings.supported_symbols)
    # DML statements return a CursorResult; execute() is typed as the generic Result.
    result = cast(
        CursorResult[Any],
        await session.execute(delete(WatchlistItem).where(WatchlistItem.symbol == normalized)),
    )
    await session.commit()
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Par nije u watchlist-i")
    return Response(status_code=204)
