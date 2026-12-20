from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.api.dependencies import get_alert_service, get_market_service, normalize_symbol
from app.api.rate_limit import write_limiter
from app.models import PriceAlert
from app.schemas.alert import AlertCheckOut, AlertCreate, AlertOut, AlertUpdate
from app.schemas.error import (
    RATE_LIMITED,
    UNKNOWN_SYMBOL,
    error_response,
    validation_error,
    validation_or_error,
)
from app.services.alert_service import AlertExpiredError, AlertService
from app.services.exchange_client import quote_asset, to_display_symbol
from app.services.market_data_service import MarketDataService

router = APIRouter(prefix="/api/alerts", tags=["alerts"])
partials_router = APIRouter(prefix="/partials", include_in_schema=False)

templates = Jinja2Templates(directory="app/templates")
templates.env.filters["display_symbol"] = to_display_symbol
# Currency label next to prices, e.g. "75000 EUR"; empty for an unknown quote currency.
templates.env.filters["quote_asset"] = lambda symbol: quote_asset(symbol) or ""


def days_word(days: int) -> str:
    # Serbian: 1, 21, 31 ... dan; everything else (2-4 included) dana.
    return "dan" if days % 10 == 1 and days % 100 != 11 else "dana"


def expires_in_text(expires_at: datetime, now: datetime | None = None) -> str:
    """'Ističe za 3 dana' style countdown, rounded down to the largest whole unit."""
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    left = expires_at - (now or datetime.now(UTC))
    if left >= timedelta(days=1):
        return f"Ističe za {left.days} {days_word(left.days)}"
    if left >= timedelta(hours=1):
        return f"Ističe za {left // timedelta(hours=1)} h"
    if left >= timedelta(minutes=1):
        return f"Ističe za {left // timedelta(minutes=1)} min"
    return "Ističe za manje od minuta"


templates.env.filters["expires_in"] = expires_in_text

Alerts = Annotated[AlertService, Depends(get_alert_service)]
MarketService = Annotated[MarketDataService, Depends(get_market_service)]
RateLimited = [Depends(write_limiter)]

MAX_ACTIVE_ALERTS = 50
TOO_MANY_ALERTS = f"Najviše {MAX_ACTIVE_ALERTS} aktivnih alerta; obriši ili isključi neki"
ALERT_EXPIRED = "Rok alerta je istekao; za ponovno uključivanje postavi novi rok ili ga obriši"
INVALID_EXPIRY = "Neispravan rok: mora biti u budućnosti i najviše godinu dana unapred."
# Choices of the alert form; "date" sends its own expires_at instead.
EXPIRY_PRESETS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30)}
ALERT_NOT_FOUND = error_response("No alert with this id.", "Alert ne postoji")

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# 9999-12-31T23:59:59.999Z; anything larger would overflow datetime and end in a 500.
MAX_TIME_MS = 253_402_300_799_999
LAST_MICROSECONDS = timedelta(microseconds=999)
TriggeredMs = Annotated[
    int | None,
    Query(ge=0, le=MAX_TIME_MS, description="UTC milliseconds, inclusive."),
]


def from_ms(ms: int) -> datetime:
    # timedelta keeps whole milliseconds exact, unlike datetime.fromtimestamp(ms / 1000).
    return EPOCH + timedelta(milliseconds=ms)


@router.get(
    "",
    response_model=list[AlertOut],
    summary="List price alerts",
    description=(
        "All alerts (newest first), or only active (active=true) or inactive (active=false) "
        "ones. symbol limits the list to one pair. With triggered_from_ms or triggered_to_ms "
        "only fired alerts in that period are returned, sorted by triggered_at (oldest first)."
    ),
    responses={
        404: UNKNOWN_SYMBOL,
        422: validation_or_error(
            "active is not a boolean, a time is not an integer in range, or "
            "triggered_from_ms > triggered_to_ms."
        ),
    },
)
async def list_alerts(
    alert_service: Alerts,
    service: MarketService,
    active: bool | None = None,
    symbol: str | None = None,
    triggered_from_ms: TriggeredMs = None,
    triggered_to_ms: TriggeredMs = None,
) -> list[PriceAlert]:
    normalized = (
        None if symbol is None else normalize_symbol(symbol, service.settings.supported_symbols)
    )
    if (
        triggered_from_ms is not None
        and triggered_to_ms is not None
        and triggered_from_ms > triggered_to_ms
    ):
        raise HTTPException(
            status_code=422, detail="triggered_from_ms mora biti manje ili jednako triggered_to_ms"
        )
    if triggered_from_ms is None and triggered_to_ms is None:
        return await alert_service.list_alerts(active, normalized)
    return await alert_service.list_triggered(
        normalized,
        None if triggered_from_ms is None else from_ms(triggered_from_ms),
        # triggered_at has microseconds; the whole triggered_to_ms millisecond counts.
        None if triggered_to_ms is None else from_ms(triggered_to_ms) + LAST_MICROSECONDS,
        active,
    )


@router.post(
    "",
    response_model=AlertOut,
    status_code=201,
    dependencies=RateLimited,
    summary="Create a price alert",
    description=(
        "Fires once when the live price reaches the target. "
        f"At most {MAX_ACTIVE_ALERTS} alerts can be active at a time."
    ),
    responses={
        400: error_response(f"Already {MAX_ACTIVE_ALERTS} active alerts.", TOO_MANY_ALERTS),
        422: validation_error(
            "Unsupported symbol, unknown condition, a target price not greater than 0 "
            "or with more than 8 decimals, or expires_at not in the next year."
        ),
        429: RATE_LIMITED,
    },
)
async def create_alert(payload: AlertCreate, alert_service: Alerts) -> PriceAlert:
    if alert_service.active_count() >= MAX_ACTIVE_ALERTS:
        raise HTTPException(status_code=400, detail=TOO_MANY_ALERTS)
    return await alert_service.create(payload)


@router.post(
    "/check",
    response_model=AlertCheckOut,
    summary="Check a price alert before creating it",
    description=(
        "Takes the same body as creating an alert and tells whether its condition is already "
        "met by the live price, i.e. whether it would fire right away. Creates nothing. "
        "already_met is null when there is no fresh price."
    ),
    responses={
        422: validation_error(
            "Unsupported symbol, unknown condition, or a target price not greater than 0 "
            "or with more than 8 decimals."
        ),
    },
)
async def check_alert(payload: AlertCreate, alert_service: Alerts) -> AlertCheckOut:
    return alert_service.check(payload)


@router.patch(
    "/{alert_id}",
    response_model=AlertOut,
    dependencies=RateLimited,
    summary="Update a price alert",
    description=(
        "Turns an alert on or off, changes its target price, or sets (expires_at) or removes "
        "(expires_at: null) its deadline. Turning a fired alert back on clears triggered_at; "
        "turning on an alert whose deadline has passed needs a new deadline or null."
    ),
    responses={
        404: ALERT_NOT_FOUND,
        422: validation_or_error(
            "Non-integer id, invalid target price, expires_at not in the next year, or "
            "turning on an alert whose deadline has passed."
        ),
        429: RATE_LIMITED,
    },
)
async def update_alert(alert_id: int, payload: AlertUpdate, alert_service: Alerts) -> PriceAlert:
    try:
        alert = await alert_service.update(alert_id, payload)
    except AlertExpiredError:
        raise HTTPException(status_code=422, detail=ALERT_EXPIRED) from None
    if alert is None:
        raise HTTPException(status_code=404, detail="Alert ne postoji")
    return alert


@router.delete(
    "/{alert_id}",
    status_code=204,
    dependencies=RateLimited,
    summary="Delete a price alert",
    description="Deletes the alert; the response has no body.",
    responses={
        404: ALERT_NOT_FOUND,
        422: validation_error("Non-integer id."),
        429: RATE_LIMITED,
    },
)
async def delete_alert(alert_id: int, alert_service: Alerts) -> Response:
    if not await alert_service.delete(alert_id):
        raise HTTPException(status_code=404, detail="Alert ne postoji")
    return Response(status_code=204)


# The pair page shows only its own pair, and of the fired alerts only the latest ones.
PAIR_TRIGGERED_LIMIT = 10
# ?pair= limits the list to one pair; the form field "symbol" is the new alert's own pair.
PairScope = Annotated[str | None, Query(alias="pair")]


def scope_symbol(pair: str | None, service: MarketDataService) -> str | None:
    return None if pair is None else normalize_symbol(pair, service.settings.supported_symbols)


async def render_alerts_list(
    request: Request,
    alert_service: AlertService,
    error: str | None = None,
    pair: str | None = None,
) -> HTMLResponse:
    alerts = await alert_service.list_alerts(symbol=pair)
    triggered = [alert for alert in alerts if alert.status == "triggered"]
    if pair is not None:
        triggered.sort(key=lambda alert: alert.triggered_at or EPOCH, reverse=True)
        triggered = triggered[:PAIR_TRIGGERED_LIMIT]
    context = {
        "active": [alert for alert in alerts if alert.status == "active"],
        "triggered": triggered,
        "disabled": [alert for alert in alerts if alert.status == "disabled"],
        "expired": [alert for alert in alerts if alert.status == "expired"],
        "error": error,
        "pair": pair,
    }
    return templates.TemplateResponse(request, "partials/alerts_list.html", context)


@partials_router.get("/alerts", response_class=HTMLResponse)
async def alerts_partial(
    request: Request, alert_service: Alerts, service: MarketService, pair: PairScope = None
) -> HTMLResponse:
    return await render_alerts_list(request, alert_service, pair=scope_symbol(pair, service))


@partials_router.post("/alerts", response_class=HTMLResponse, dependencies=RateLimited)
async def create_alert_partial(
    request: Request,
    alert_service: Alerts,
    service: MarketService,
    symbol: Annotated[str, Form()],
    condition: Annotated[str, Form()],
    target_price: Annotated[str, Form()],
    expires_in: Annotated[str, Form()] = "",
    # Filled by alertcheck.js from the date picker: the end of that day in the browser's zone.
    expires_at: Annotated[str, Form()] = "",
    pair: PairScope = None,
) -> HTMLResponse:
    scope = scope_symbol(pair, service)
    preset = EXPIRY_PRESETS.get(expires_in)
    deadline: datetime | str | None = None
    if preset is not None:
        deadline = datetime.now(UTC) + preset
    elif expires_in == "date":
        deadline = expires_at
    elif expires_in:
        return await render_alerts_list(request, alert_service, error=INVALID_EXPIRY, pair=scope)
    try:
        payload = AlertCreate(
            symbol=symbol, condition=condition, target_price=target_price, expires_at=deadline
        )
    except ValidationError as exc:
        if any(error["loc"][:1] == ("expires_at",) for error in exc.errors()):
            return await render_alerts_list(
                request, alert_service, error=INVALID_EXPIRY, pair=scope
            )
        # Status 200 on purpose: htmx does not swap 4xx responses into the page by default,
        # and the message has to appear next to the form.
        return await render_alerts_list(
            request,
            alert_service,
            error="Neispravan alert: izaberi par i uslov i unesi cenu veću od 0 "
            "(najviše 8 decimala).",
            pair=scope,
        )
    if alert_service.active_count() >= MAX_ACTIVE_ALERTS:
        return await render_alerts_list(request, alert_service, error=TOO_MANY_ALERTS, pair=scope)
    await alert_service.create(payload)
    return await render_alerts_list(request, alert_service, pair=scope)


@partials_router.post(
    "/alerts/{alert_id}/toggle", response_class=HTMLResponse, dependencies=RateLimited
)
async def toggle_alert_partial(
    request: Request,
    alert_id: int,
    alert_service: Alerts,
    service: MarketService,
    pair: PairScope = None,
) -> HTMLResponse:
    """Turns an active alert off, or an inactive one (off, fired or expired) back on.

    An alert whose deadline has passed comes back on without a deadline.
    """
    scope = scope_symbol(pair, service)
    alert = await alert_service.get(alert_id)
    # An alert deleted meanwhile (e.g. in another tab) is simply missing from the fresh list.
    if alert is not None:
        if not alert.is_active and alert_service.active_count() >= MAX_ACTIVE_ALERTS:
            return await render_alerts_list(
                request, alert_service, error=TOO_MANY_ALERTS, pair=scope
            )
        if alert.is_expired():
            change = AlertUpdate(is_active=True, expires_at=None)
        else:
            change = AlertUpdate(is_active=not alert.is_active)
        try:
            await alert_service.update(alert_id, change)
        except AlertExpiredError:
            # The deadline passed between reading the alert and turning it on.
            return await render_alerts_list(request, alert_service, error=ALERT_EXPIRED, pair=scope)
    return await render_alerts_list(request, alert_service, pair=scope)


@partials_router.delete("/alerts/{alert_id}", response_class=HTMLResponse, dependencies=RateLimited)
async def delete_alert_partial(
    request: Request,
    alert_id: int,
    alert_service: Alerts,
    service: MarketService,
    pair: PairScope = None,
) -> HTMLResponse:
    scope = scope_symbol(pair, service)
    # An alert that is already gone is not an error here: the outcome is the same.
    await alert_service.delete(alert_id)
    return await render_alerts_list(request, alert_service, pair=scope)
