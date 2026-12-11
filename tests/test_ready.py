import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

import app.main as main_module
from app.api.dependencies import get_market_service
from app.config import Settings
from app.database import get_session
from app.main import app
from app.services.market_data_service import MarketDataService


class FailingSession:
    async def execute(self, _statement):
        raise OperationalError("SELECT 1", {}, Exception("disk I/O error in /secret/path.db"))


class SlowSession:
    async def execute(self, _statement):
        await asyncio.sleep(1)


@pytest.fixture
def service() -> MarketDataService:
    # Never started, so there is no Binance connection; tests set the state they need.
    return MarketDataService(Settings(_env_file=None))


@pytest.fixture
def client(service, session):
    original_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_market_service] = lambda: service
    app.dependency_overrides[get_session] = lambda: session
    # No `with` block: the lifespan (and the real Binance client) does not start.
    yield TestClient(app)
    app.dependency_overrides.clear()
    app.dependency_overrides.update(original_overrides)


def connect(service: MarketDataService, last_message_age_seconds: float = 0) -> None:
    service.client.status = "connected"
    service.client.last_message_at = datetime.now(UTC) - timedelta(seconds=last_message_age_seconds)


def disconnect_with_stale_data(service: MarketDataService) -> None:
    service.client.status = "reconnecting"
    service.client.last_message_at = datetime.now(UTC) - timedelta(minutes=5)


def test_ready_answers_200_when_everything_works(client, service):
    connect(service)

    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {
        "ready": True,
        "checks": {
            "database": {"ok": True},
            "exchange": {"ok": True, "exchange_connection": "connected", "price_source": "ws"},
        },
    }
    assert response.headers["cache-control"] == "no-store"


def test_ready_answers_503_when_database_fails(client, service):
    connect(service)
    app.dependency_overrides[get_session] = lambda: FailingSession()

    response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["ready"] is False
    assert body["checks"]["database"] == {"ok": False, "reason": "Upit ka bazi nije uspeo"}
    assert body["checks"]["exchange"]["ok"] is True
    # The response must not reveal the error, the code or file paths.
    assert "secret" not in response.text
    assert "Traceback" not in response.text
    assert client.get("/health").status_code == 200


def test_ready_answers_503_when_database_is_too_slow(client, service, monkeypatch):
    connect(service)
    monkeypatch.setattr(main_module, "READY_DATABASE_TIMEOUT_SECONDS", 0.01)
    app.dependency_overrides[get_session] = lambda: SlowSession()

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["database"] == {
        "ok": False,
        "reason": "Baza nije odgovorila na vreme",
    }


def test_ready_answers_503_when_disconnected_and_data_is_stale(client, service):
    disconnect_with_stale_data(service)

    response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["ready"] is False
    assert body["checks"]["database"] == {"ok": True}
    assert body["checks"]["exchange"] == {
        "ok": False,
        "exchange_connection": "reconnecting",
        "price_source": "ws",
        "reason": "Veza sa Binance-om je prekinuta, a podaci su zastareli",
    }
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/health").status_code == 200


async def test_ready_accepts_fresh_rest_fallback_prices(client, service):
    disconnect_with_stale_data(service)
    # An empty successful round: the stream is down, but REST prices are current.
    await service.handle_rest_tickers([])

    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json()["checks"]["exchange"] == {
        "ok": True,
        "exchange_connection": "reconnecting",
        "price_source": "rest",
    }


def test_ready_accepts_connected_stream_without_recent_message(client, service):
    # A quiet stream is still a working one; the client reconnects on its own timeout.
    connect(service, last_message_age_seconds=600)

    assert client.get("/ready").status_code == 200


@pytest.mark.parametrize("state", ["ok", "database_down", "exchange_down"])
def test_health_stays_200_whatever_ready_says(client, service, state):
    if state == "exchange_down":
        disconnect_with_stale_data(service)
    else:
        connect(service)
    if state == "database_down":
        app.dependency_overrides[get_session] = lambda: FailingSession()

    assert client.get("/health").status_code == 200


def test_ready_is_not_rate_limited(client, service):
    connect(service)

    statuses = {client.get("/ready").status_code for _ in range(100)}

    assert statuses == {200}
