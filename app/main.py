import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler as default_http_exception_handler,
)
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import __version__
from app.api.dependencies import get_market_service, parse_symbol
from app.api.routes_alerts import partials_router as alerts_partials_router
from app.api.routes_alerts import router as alerts_router
from app.api.routes_convert import router as convert_router
from app.api.routes_export import router as export_router
from app.api.routes_history import router as history_router
from app.api.routes_market import router as market_router
from app.api.routes_notes import router as notes_router
from app.api.routes_pairs import pairs_router, tags_router
from app.api.routes_paper import router as paper_router
from app.api.routes_status import router as status_router
from app.api.routes_watchlist import router as watchlist_router
from app.config import get_settings, settings_summary
from app.database import SessionLocal, get_session, init_db
from app.middleware import (
    NoStoreLiveDataMiddleware,
    RequestIdFilter,
    RequestTimingMiddleware,
)
from app.schemas.error import ErrorResponse
from app.schemas.orderbook import OrderBookSnapshot
from app.services.alert_service import AlertService
from app.services.candle_service import CandleService
from app.services.converter import EUR, base_assets
from app.services.exchange_client import (
    BinanceRestClient,
    ExchangeUnavailableError,
    quote_asset,
    to_display_symbol,
)
from app.services.history_service import HistoryService
from app.services.market_data_service import MarketDataService, MarketEvent
from app.services.orderbook_service import OrderBookService
from app.services.pair_stats_service import PairStatsService
from app.services.paper_trading_service import PaperTradingService
from app.services.precision_service import PrecisionService
from app.services.rest_fallback import RestFallbackPoller
from app.services.runtime_stats import RuntimeStats
from app.websocket.manager import ConnectionManager
from app.websocket.routes import market_event_message, orderbook_message
from app.websocket.routes import router as websocket_router

LOG_FORMAT = "%(asctime)s %(levelname)s [req=%(request_id)s] %(name)s: %(message)s"


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler()
    # On the handler, not a logger: a logger's filters skip records from its child loggers.
    handler.addFilter(RequestIdFilter())
    logging.basicConfig(level=level.upper(), format=LOG_FORMAT, handlers=[handler])
    # uvicorn sets up its own handlers before importing the app; handing its records to
    # the root logger gives server and application lines the same format.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True


settings = get_settings()
configure_logging(settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info(settings_summary(get_settings(), __version__))
    await init_db()
    stats = RuntimeStats()
    orderbook_service = OrderBookService(get_settings())
    service = MarketDataService(get_settings(), stats, on_depth=orderbook_service.handle_snapshot)
    manager = ConnectionManager(stats)
    rest_client = BinanceRestClient(get_settings(), stats=stats)
    candle_service = CandleService(rest_client, SessionLocal, stats=stats)
    alert_service = AlertService(SessionLocal, service, manager, stats)
    await alert_service.load_active()
    app.state.runtime_stats = stats
    app.state.market_service = service
    app.state.orderbook_service = orderbook_service
    app.state.connection_manager = manager
    app.state.candle_service = candle_service
    app.state.history_service = HistoryService(rest_client)
    app.state.pair_stats_service = PairStatsService(rest_client.get_window_stats)
    app.state.alert_service = alert_service

    async def broadcast_market_event(event: MarketEvent) -> None:
        await manager.broadcast(market_event_message(event, service))

    async def send_orderbook(snapshot: OrderBookSnapshot) -> None:
        await manager.send_orderbook(
            snapshot.symbol, snapshot.last_update_id, orderbook_message(snapshot)
        )

    # Browsers only need each pair's newest price; storage and alerts must see every event.
    service.subscribe(broadcast_market_event, name="browser_broadcast", policy="latest")
    orderbook_service.subscribe(send_orderbook)
    service.subscribe(candle_service.handle_event, name="candle_storage", policy="keep_all")
    service.subscribe(alert_service.handle_event, name="alerts", policy="keep_all")
    await service.start()
    cleanup_task = asyncio.create_task(
        candle_service.run_cleanup(get_settings().candle_retention_days)
    )
    app.state.candle_cleanup_task = cleanup_task
    rest_fallback = RestFallbackPoller(
        service,
        lambda: rest_client.get_tickers(get_settings().supported_symbols),
        after_seconds=get_settings().rest_fallback_after_seconds,
        interval_seconds=get_settings().rest_fallback_interval_seconds,
    )
    rest_fallback_task = asyncio.create_task(rest_fallback.run())
    app.state.rest_fallback_task = rest_fallback_task
    precision_service = PrecisionService(
        lambda: rest_client.get_exchange_info(get_settings().supported_symbols),
        get_settings().supported_symbols,
    )
    app.state.precision_service = precision_service
    paper_service = PaperTradingService(
        SessionLocal, service, get_settings(), precision_service, manager
    )
    await paper_service.ensure_account()
    app.state.paper_service = paper_service
    # "latest": a valuation only needs to know that a held pair's price moved.
    service.subscribe(paper_service.handle_event, name="paper_valuation", policy="latest")
    # "keep_all": a short price spike must still fill the limit orders it reaches.
    service.subscribe(
        paper_service.handle_limit_event, name="paper_limit_orders", policy="keep_all"
    )
    # "keep_all" too: a stop-loss must not miss the tick that crossed its level.
    service.subscribe(paper_service.handle_exit_event, name="paper_exits", policy="keep_all")
    paper_service.start()
    # In the background: startup must not wait for Binance, and the decimals are optional.
    precision_task = asyncio.create_task(precision_service.run())
    yield
    # Cancelled before the REST client closes, so no request uses a closed client.
    for task in (cleanup_task, rest_fallback_task, precision_task):
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    await paper_service.stop()
    # Stops the stream, then lets the subscriber queues drain (at most 5 s) before the
    # REST client and database they may still use go away.
    await service.stop()
    await rest_client.close()


API_DESCRIPTION = """
Live prices for EUR crypto pairs from Binance, with a watchlist, price alerts, a currency
converter and a historical value calculator.

**Informational only.** ChangeWatch Crypto shows market data; it does not place orders,
hold funds or execute trades.

Prices and amounts are decimal strings (e.g. `"72309.76"`) so no precision is lost.
Live updates are also pushed over the WebSocket at `/ws/market`.
"""

OPENAPI_TAGS = [
    {"name": "markets", "description": "Live prices, 24h statistics and chart candles."},
    {"name": "convert", "description": "Convert amounts between EUR and crypto at live prices."},
    {
        "name": "history",
        "description": "What an amount invested in the past would be worth today.",
    },
    {"name": "watchlist", "description": "Pairs the user follows, stored in the database."},
    {"name": "alerts", "description": "Price alerts that fire once when a target is reached."},
    {"name": "notes", "description": "Text notes tied to a moment on a pair's chart."},
    {"name": "tags", "description": "Colored labels the user creates and gives to pairs."},
    {"name": "pairs", "description": "Tags and a short note per pair, shared by every visitor."},
    {"name": "export", "description": "Download candles, notes and alerts as CSV files."},
    {
        "name": "paper",
        "description": (
            "VIRTUAL trading with made-up EUR at live prices; no order is ever sent to the "
            "exchange. One account shared by every visitor."
        ),
    },
    {"name": "status", "description": "Runtime diagnostics of the server."},
]

app = FastAPI(
    title="ChangeWatch Crypto",
    version=__version__,
    description=API_DESCRIPTION,
    openapi_tags=OPENAPI_TAGS,
    lifespan=lifespan,
)
app.add_middleware(RequestTimingMiddleware)
app.add_middleware(NoStoreLiveDataMiddleware)
# Added last, so it is the outermost layer: it compresses the response after the other
# middleware set their headers, and Server-Timing measures the app, not the compression.
# Below 1000 bytes (e.g. /health) the gzip header and CPU cost outweigh the saving.
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.include_router(market_router)
app.include_router(convert_router)
app.include_router(history_router)
app.include_router(status_router)
app.include_router(watchlist_router)
app.include_router(alerts_router)
app.include_router(alerts_partials_router)
app.include_router(notes_router)
app.include_router(tags_router)
app.include_router(pairs_router)
app.include_router(export_router)
app.include_router(paper_router)
app.include_router(websocket_router)


@app.exception_handler(ExchangeUnavailableError)
async def exchange_unavailable_handler(
    request: Request, exc: ExchangeUnavailableError
) -> JSONResponse:
    logger.warning("Exchange unavailable on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(status_code=503, content={"detail": "Berza trenutno nije dostupna"})


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
    is_api = request.url.path.startswith("/api/")
    # The router raises 404 before any endpoint is chosen; a route's own 404 (e.g. an
    # unknown symbol) has an endpoint and keeps its message.
    route_missing = exc.status_code == 404 and "endpoint" not in request.scope
    if route_missing and not is_api:
        return render_not_found(
            request, heading="Stranica ne postoji", back_text="← Nazad na dashboard"
        )
    if route_missing:
        return error_response(404, "Nepostojeća API adresa")
    # Only the router raises 405, and it already lists the allowed methods in Allow.
    if exc.status_code == 405 and is_api:
        return error_response(405, "Metoda nije dozvoljena", exc.headers)
    return await default_http_exception_handler(request, exc)


def error_response(
    status_code: int, detail: str, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    body = ErrorResponse(detail=detail).model_dump()
    return JSONResponse(status_code=status_code, content=body, headers=headers)


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, exc: Exception) -> JSONResponse:
    # The full trace goes to the log only; the response must not reveal code or paths.
    logger.error("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": "Interna greška"})


app.mount("/static", StaticFiles(directory="app/static"), name="static")

templates = Jinja2Templates(directory="app/templates")

MarketService = Annotated[MarketDataService, Depends(get_market_service)]


def render_not_found(
    request: Request, *, heading: str, back_text: str, message: str | None = None
) -> HTMLResponse:
    context = {"heading": heading, "message": message, "back_text": back_text}
    return templates.TemplateResponse(request, "not_found.html", context, status_code=404)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard(request: Request, service: MarketService) -> HTMLResponse:
    # Only the pair list is rendered on the server; prices arrive over /ws/market.
    pairs = [
        {"symbol": symbol, "display_symbol": to_display_symbol(symbol)}
        for symbol in service.settings.supported_symbols
    ]
    currencies = [EUR, *base_assets(service.settings.supported_symbols)]
    return templates.TemplateResponse(
        request, "index.html", {"pairs": pairs, "currencies": currencies}
    )


@app.get("/pair/{symbol}", response_class=HTMLResponse, include_in_schema=False)
async def pair_page(request: Request, symbol: str, service: MarketService) -> Response:
    normalized = parse_symbol(symbol, service.settings.supported_symbols)
    if normalized is None:
        return render_not_found(
            request,
            heading="Par ne postoji",
            message=f"Par „{symbol}” nije među podržanim parovima.",
            back_text="← Svi parovi",
        )
    if symbol != normalized:
        # One address per pair, so links and bookmarks all point to /pair/BTCEUR.
        url = request.url.replace(path=f"/pair/{normalized}")
        return RedirectResponse(str(url), status_code=301)
    pair = {
        "symbol": normalized,
        "display_symbol": to_display_symbol(normalized),
        "quote_asset": quote_asset(normalized) or EUR,
    }
    # ← and → walk the pairs in the dashboard's default order and stop at either end.
    symbols = service.settings.supported_symbols
    index = symbols.index(normalized)
    context = {
        "pair": pair,
        "previous_symbol": symbols[index - 1] if index > 0 else None,
        "next_symbol": symbols[index + 1] if index + 1 < len(symbols) else None,
    }
    return templates.TemplateResponse(request, "pair.html", context)


# Hidden from /docs: it is for the deploy platform's health checks, not for API clients.
@app.get("/health", include_in_schema=False)
async def health(service: MarketService) -> dict[str, Any]:
    client = service.client
    seconds_since_last_message = None
    if client.last_message_at is not None:
        age = datetime.now(UTC) - client.last_message_at
        seconds_since_last_message = round(age.total_seconds(), 1)
    # Always HTTP 200: the deploy platform restarts unhealthy containers, and a restart
    # does not fix a Binance outage. "degraded" says the server runs without live data.
    return {
        "status": "ok" if client.status == "connected" else "degraded",
        # Pages compare it after a reconnect to offer a reload when a new release is live.
        "version": __version__,
        "exchange_connection": client.status,
        "seconds_since_last_message": seconds_since_last_message,
    }


READY_DATABASE_TIMEOUT_SECONDS = 2.0


# Readiness, unlike /health: 503 tells the platform to send no traffic here until both the
# database and Binance data are usable. It reads only existing state, so a probe never
# opens a Binance connection or spends REST weight.
@app.get("/ready", include_in_schema=False)
async def ready(
    service: MarketService, session: Annotated[AsyncSession, Depends(get_session)]
) -> JSONResponse:
    checks = {
        "database": await check_database(session),
        "exchange": check_exchange(service),
    }
    is_ready = all(check["ok"] for check in checks.values())
    return JSONResponse(
        status_code=200 if is_ready else 503, content={"ready": is_ready, "checks": checks}
    )


async def check_database(session: AsyncSession) -> dict[str, Any]:
    try:
        await asyncio.wait_for(session.execute(text("SELECT 1")), READY_DATABASE_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            "Readiness: database did not answer in %.0f s", READY_DATABASE_TIMEOUT_SECONDS
        )
        return {"ok": False, "reason": "Baza nije odgovorila na vreme"}
    except Exception:
        # Any failure makes the database unusable; the trace goes to the log only.
        logger.warning("Readiness: database check failed", exc_info=True)
        return {"ok": False, "reason": "Upit ka bazi nije uspeo"}
    return {"ok": True}


def check_exchange(service: MarketDataService) -> dict[str, Any]:
    status = service.client.status
    result: dict[str, Any] = {
        "ok": True,
        "exchange_connection": status,
        "price_source": service.price_source,
    }
    # Fresh REST fallback prices count: the app stays useful while the stream is down.
    if status != "connected" and not service.data_is_fresh():
        result["ok"] = False
        result["reason"] = "Veza sa Binance-om je prekinuta, a podaci su zastareli"
    return result
