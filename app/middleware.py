import logging
import re
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

SLOW_REQUEST_MS = 500
# Polled by the deploy platform and fetched on every page load; logging them would bury
# the requests worth reading.
QUIET_PATHS = ("/health", "/ready")
QUIET_PREFIXES = ("/static/",)
# Responses that show the current state: a cached copy would show a stale price. Candles
# (/api/markets/{symbol}/candles) are history and /static files never change, so neither matches.
LIVE_DATA_PATH = re.compile(
    r"^/health$|^/ready$|^/api/status$|^/api/convert$|^/api/markets(/[^/]+(/orderbook)?)?$"
    r"|^/api/pairs/[^/]+/summary$|^/api/paper(/.*)?$"
)
REQUEST_ID_HEADER = "X-Request-ID"
# A client-chosen ID ends up in every log line, so it must not carry spaces, newlines or
# other characters that could forge or break a line.
VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
NO_REQUEST_ID = "-"

# A ContextVar, not a global: concurrent requests run in separate asyncio tasks, and each
# task sees only the value set in its own context.
request_id_var: ContextVar[str] = ContextVar("request_id", default=NO_REQUEST_ID)


class RequestIdFilter(logging.Filter):
    """Adds `request_id` to every record, so the format can use "[req=%(request_id)s]"."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def choose_request_id(client_value: str | None) -> str:
    """The client's X-Request-ID when it is valid, otherwise a new short ID."""
    if client_value is not None and VALID_REQUEST_ID.fullmatch(client_value):
        return client_value
    return uuid.uuid4().hex[:8]


class RequestTimingMiddleware:
    """Logs one line per HTTP request and adds Server-Timing and X-Request-ID headers.

    The request ID is set in `request_id_var` for the whole request, so every log line
    written while handling it (including this one) carries the same ID.

    Plain ASGI instead of BaseHTTPMiddleware: WebSocket scopes pass through untouched,
    and exceptions reach the app's error handlers unchanged.
    """

    def __init__(self, app: ASGIApp, clock: Callable[[], float] = time.perf_counter) -> None:
        self.app = app
        self.clock = clock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = self.clock()
        status = 500
        request_id = choose_request_id(Headers(scope=scope).get(REQUEST_ID_HEADER))
        token = request_id_var.set(request_id)

        async def send_with_timing(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers.append("Server-Timing", f"app;dur={self._elapsed_ms(start):.1f}")
                headers[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_timing)
        except Exception:
            # Re-raised so the app's exception handler still builds the 500 response.
            log_request(scope, 500, self._elapsed_ms(start))
            raise
        else:
            log_request(scope, status, self._elapsed_ms(start))
        finally:
            request_id_var.reset(token)

    def _elapsed_ms(self, start: float) -> float:
        return (self.clock() - start) * 1000


class NoStoreLiveDataMiddleware:
    """Adds "Cache-Control: no-store" to HTTP responses with live data (LIVE_DATA_PATH)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not LIVE_DATA_PATH.match(scope["path"]):
            await self.app(scope, receive, send)
            return

        async def send_with_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_no_store)


def log_request(scope: Scope, status: int, duration_ms: float) -> None:
    # scope["path"] never contains the query string, which may carry user input.
    path = scope["path"]
    if path in QUIET_PATHS or path.startswith(QUIET_PREFIXES):
        return
    level = logging.WARNING if duration_ms > SLOW_REQUEST_MS else logging.INFO
    logger.log(level, "%s %s %d %.1fms", scope["method"], path, status, duration_ms)
