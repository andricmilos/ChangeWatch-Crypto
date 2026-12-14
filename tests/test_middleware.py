import asyncio
import logging
import re

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api.dependencies import get_market_service
from app.config import Settings
from app.main import LOG_FORMAT, app
from app.middleware import (
    NoStoreLiveDataMiddleware,
    RequestIdFilter,
    RequestTimingMiddleware,
)
from app.services.market_data_service import MarketDataService

MIDDLEWARE_LOGGER = "app.middleware"


def middleware_records(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == MIDDLEWARE_LOGGER]


@pytest.fixture
def client(caplog):
    caplog.set_level(logging.INFO, logger=MIDDLEWARE_LOGGER)
    # Never started, so there is no Binance connection.
    service = MarketDataService(Settings(_env_file=None))
    original_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_market_service] = lambda: service
    # No `with` block: the lifespan (and the real Binance client) does not start.
    yield TestClient(app)
    app.dependency_overrides.clear()
    app.dependency_overrides.update(original_overrides)


def fake_clock(step_seconds: float):
    """Each call returns a time `step_seconds` later than the previous one."""
    now = 0.0

    def clock() -> float:
        nonlocal now
        current = now
        now += step_seconds
        return current

    return clock


def make_test_app(clock=None) -> FastAPI:
    test_app = FastAPI()
    if clock is None:
        test_app.add_middleware(RequestTimingMiddleware)
    else:
        test_app.add_middleware(RequestTimingMiddleware, clock=clock)

    @test_app.get("/api/ping")
    async def ping() -> dict[str, str]:
        return {"status": "ok"}

    @test_app.get("/api/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    @test_app.exception_handler(Exception)
    async def error_handler(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": "Interna greška"})

    return test_app


def test_response_has_server_timing_header(client):
    response = client.get("/api/markets")

    assert response.status_code == 200
    assert re.fullmatch(r"app;dur=\d+(\.\d+)?", response.headers["Server-Timing"])


def test_api_request_logs_one_line(client, caplog):
    client.get("/api/markets")

    records = middleware_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert re.fullmatch(r"GET /api/markets 200 \d+\.\dms", records[0].getMessage())


def test_health_and_static_are_not_logged(client, caplog):
    health = client.get("/health")
    static = client.get("/static/css/style.css")

    assert health.status_code == 200
    assert static.status_code == 200
    assert "Server-Timing" in health.headers
    assert middleware_records(caplog) == []


def test_query_string_is_not_logged(client, caplog):
    client.get("/api/markets?secret=hunter2")

    message = middleware_records(caplog)[0].getMessage()
    assert message.startswith("GET /api/markets 200 ")
    assert "secret" not in message
    assert "?" not in message


def test_slow_request_logs_warning(caplog):
    caplog.set_level(logging.INFO, logger=MIDDLEWARE_LOGGER)
    client = TestClient(make_test_app(clock=fake_clock(step_seconds=0.6)))

    response = client.get("/api/ping")

    assert response.status_code == 200
    records = middleware_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].getMessage().startswith("GET /api/ping 200 ")


def test_route_exception_logs_500_and_reaches_error_handler(caplog):
    caplog.set_level(logging.INFO, logger=MIDDLEWARE_LOGGER)
    client = TestClient(make_test_app(), raise_server_exceptions=False)

    response = client.get("/api/boom")

    assert response.status_code == 500
    assert response.json() == {"detail": "Interna greška"}
    records = middleware_records(caplog)
    assert len(records) == 1
    assert re.fullmatch(r"GET /api/boom 500 \d+\.\dms", records[0].getMessage())


LIVE_DATA_PATHS = [
    "/api/markets",
    "/api/markets/BTCEUR",
    "/api/markets/meta",
    "/api/markets/BTCEUR/orderbook",
    "/api/status",
    "/api/convert",
    "/health",
]


def make_no_store_app() -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(NoStoreLiveDataMiddleware)

    async def ok() -> dict[str, str]:
        return {"status": "ok"}

    for path in [*LIVE_DATA_PATHS, "/api/markets/BTCEUR/candles"]:
        test_app.add_api_route(path, ok)
    return test_app


@pytest.mark.parametrize("path", LIVE_DATA_PATHS)
def test_live_data_responses_are_not_stored(path):
    response = TestClient(make_no_store_app()).get(path)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"


def test_candles_response_keeps_default_caching():
    response = TestClient(make_no_store_app()).get("/api/markets/BTCEUR/candles")

    assert response.status_code == 200
    assert "Cache-Control" not in response.headers


@pytest.mark.parametrize("path", ["/api/markets", "/api/markets/BTCEUR", "/health"])
def test_app_live_data_responses_are_not_stored(client, path):
    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"


def test_small_response_is_not_gzipped(client):
    response = client.get("/health", headers={"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert "Content-Encoding" not in response.headers
    assert response.headers["Cache-Control"] == "no-store"


def test_app_static_file_is_not_marked_no_store(client):
    response = client.get("/static/css/style.css")

    assert response.status_code == 200
    assert "no-store" not in response.headers.get("Cache-Control", "")


ROUTE_LOGGER = "tests.request_id_route"


@pytest.fixture
def request_id_lines(caplog):
    """Formats captured records like the app's log handler, with the same filter."""
    caplog.set_level(logging.INFO, logger=ROUTE_LOGGER)
    request_id_filter = RequestIdFilter()
    caplog.handler.addFilter(request_id_filter)
    formatter = logging.Formatter(LOG_FORMAT)

    def lines(message_prefix: str) -> list[str]:
        return [
            formatter.format(record)
            for record in caplog.records
            if record.name == ROUTE_LOGGER and record.getMessage().startswith(message_prefix)
        ]

    yield lines
    caplog.handler.removeFilter(request_id_filter)


def make_request_id_app(barrier: asyncio.Barrier | None = None) -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(RequestTimingMiddleware)
    route_logger = logging.getLogger(ROUTE_LOGGER)

    @test_app.get("/api/work/{name}")
    async def work(name: str) -> dict[str, str]:
        route_logger.info("work %s started", name)
        if barrier is not None:
            # Both requests are in flight here, so their log lines interleave.
            await barrier.wait()
        route_logger.info("work %s finished", name)
        return {"name": name}

    return test_app


def test_response_has_generated_request_id(client):
    response = client.get("/api/markets")

    assert re.fullmatch(r"[0-9a-f]{8}", response.headers["X-Request-ID"])


def test_valid_client_request_id_is_returned():
    client = TestClient(make_request_id_app())

    response = client.get("/api/work/a", headers={"X-Request-ID": "trace-42-ABC"})

    assert response.headers["X-Request-ID"] == "trace-42-ABC"


@pytest.mark.parametrize("bad_id", ["has space", "semi;colon", "x" * 65, "line\tbreak"])
def test_invalid_client_request_id_is_replaced(bad_id):
    client = TestClient(make_request_id_app())

    response = client.get("/api/work/a", headers={"X-Request-ID": bad_id})

    assert re.fullmatch(r"[0-9a-f]{8}", response.headers["X-Request-ID"])


def test_route_log_line_contains_request_id(request_id_lines):
    client = TestClient(make_request_id_app())

    response = client.get("/api/work/a")

    request_id = response.headers["X-Request-ID"]
    lines = request_id_lines("work a")
    assert len(lines) == 2
    assert all(f"[req={request_id}] " in line for line in lines)


def test_log_outside_request_has_no_request_id(request_id_lines):
    logging.getLogger(ROUTE_LOGGER).info("work in background")

    assert request_id_lines("work in background")[0].count("[req=-] ") == 1


async def test_concurrent_requests_log_their_own_request_id(request_id_lines):
    transport = httpx.ASGITransport(app=make_request_id_app(asyncio.Barrier(2)))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response_a, response_b = await asyncio.gather(
            client.get("/api/work/a"), client.get("/api/work/b")
        )

    id_a = response_a.headers["X-Request-ID"]
    id_b = response_b.headers["X-Request-ID"]
    assert id_a != id_b
    for name, request_id in (("a", id_a), ("b", id_b)):
        lines = request_id_lines(f"work {name}")
        assert len(lines) == 2
        assert all(f"[req={request_id}] " in line for line in lines)
