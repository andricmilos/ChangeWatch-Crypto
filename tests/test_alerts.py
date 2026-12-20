import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_alert_service, get_market_service
from app.api.routes_alerts import expires_in_text
from app.config import Settings
from app.database import Base
from app.main import app
from app.models import PriceAlert
from app.schemas.alert import AlertCreate, AlertUpdate
from app.schemas.market import MarketTicker
from app.services.alert_service import AlertService, is_condition_met
from app.services.exchange_client import to_display_symbol
from app.services.market_data_service import MarketDataService

START = datetime(2025, 10, 13, 18, 40, tzinfo=UTC)


class RecordingManager:
    """Stands in for ConnectionManager and remembers every message sent to browsers."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def broadcast(self, message: dict[str, Any]) -> None:
        self.messages.append(message)


def make_ticker(price: str, symbol: str = "BTCEUR", seconds: int = 0) -> MarketTicker:
    return MarketTicker(
        symbol=symbol,
        display_symbol=to_display_symbol(symbol),
        last_price=Decimal(price),
        event_time=START + timedelta(seconds=seconds),
    )


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    # In-memory SQLite (StaticPool: one shared connection), so tests never touch
    # data/changewatch.db.
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def market_service() -> AsyncIterator[MarketDataService]:
    # Never started, so there is no Binance connection; tickers are fed in directly.
    service = MarketDataService(Settings(_env_file=None))
    service.client.status = "connected"
    # Freshness follows the connection: it counts as live while any stream sends messages.
    service.client.last_message_at = datetime.now(UTC)
    yield service
    # Torn down before session_factory, so no alert worker touches a closed database.
    await service.stop()


async def feed(market_service: MarketDataService, ticker: MarketTicker) -> None:
    """Hand a ticker in and wait until the alert worker has handled it."""
    await market_service.handle_ticker(ticker)
    await market_service.events.join()


@pytest.fixture
def manager() -> RecordingManager:
    return RecordingManager()


@pytest.fixture
async def alert_service(session_factory, market_service, manager) -> AlertService:
    service = AlertService(session_factory, market_service, manager)
    market_service.subscribe(service.handle_event)
    await service.load_active()
    return service


@pytest.fixture
def lifespan_starts(monkeypatch):
    """Fail loudly if anything starts a real MarketDataService (and so a Binance connection)."""
    starts = []

    async def forbidden_start(self):
        starts.append(self)
        raise AssertionError("Tests must not start the real Binance connection")

    monkeypatch.setattr(MarketDataService, "start", forbidden_start)
    return starts


@pytest.fixture
def client(alert_service, market_service, lifespan_starts):
    original_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_market_service] = lambda: market_service
    app.dependency_overrides[get_alert_service] = lambda: alert_service
    # No `with` block: the lifespan (real Binance client, real database) does not start.
    yield TestClient(app)
    app.dependency_overrides.clear()
    app.dependency_overrides.update(original_overrides)
    assert lifespan_starts == []


async def create_alert(service: AlertService, target: str, condition: str) -> PriceAlert:
    return await service.create(
        AlertCreate(symbol="BTCEUR", target_price=Decimal(target), condition=condition)
    )


async def load_alert(session_factory, alert_id: int) -> PriceAlert:
    async with session_factory() as session:
        return await session.scalar(select(PriceAlert).where(PriceAlert.id == alert_id))


def triggered_messages(manager: RecordingManager) -> list[dict[str, Any]]:
    return [m for m in manager.messages if m["type"] == "alert_triggered"]


# ---------- Condition ----------


@pytest.mark.parametrize(
    ("condition", "price", "expected"),
    [
        ("above", "75000", True),
        ("above", "74999.99", False),
        ("above", "75000.01", True),
        ("below", "75000", True),
        ("below", "75000.01", False),
        ("below", "74999.99", True),
    ],
)
def test_condition_at_the_boundary(condition, price, expected):
    assert is_condition_met(condition, Decimal(price), Decimal("75000")) is expected


async def test_above_fires_exactly_at_target(alert_service, market_service, manager):
    alert = await create_alert(alert_service, "75000", "above")

    await feed(market_service, make_ticker("74999.99"))
    assert triggered_messages(manager) == []

    await feed(market_service, make_ticker("75000", seconds=1))
    [message] = triggered_messages(manager)
    assert message["data"]["id"] == alert.id
    assert message["data"]["is_active"] is False
    assert message["data"]["triggered_price"] == "75000"
    assert message["data"]["display_symbol"] == "BTC/EUR"


async def test_below_fires_exactly_at_target(alert_service, market_service, manager):
    await create_alert(alert_service, "74999.99", "below")

    await feed(market_service, make_ticker("75000"))
    assert triggered_messages(manager) == []

    await feed(market_service, make_ticker("74999.99", seconds=1))
    assert len(triggered_messages(manager)) == 1


async def test_alert_for_another_symbol_is_not_checked(alert_service, market_service, manager):
    await create_alert(alert_service, "1", "above")

    await feed(market_service, make_ticker("2100", symbol="ETHEUR"))

    assert triggered_messages(manager) == []


# ---------- Exactly once ----------


async def test_100_rapid_tickers_fire_exactly_once(
    alert_service, market_service, manager, session_factory
):
    alert = await create_alert(alert_service, "75000", "above")
    await feed(market_service, make_ticker("75001"))

    # Every event above the target arrives at once, as if messages raced each other.
    events = [
        {"type": "ticker", "data": make_ticker(f"{75001 + i}", seconds=i)} for i in range(100)
    ]
    await asyncio.gather(*(alert_service.handle_event(event) for event in events))

    assert len(triggered_messages(manager)) == 1
    saved = await load_alert(session_factory, alert.id)
    assert saved.is_active is False
    assert saved.triggered_price == Decimal("75001")
    assert alert_service.active_alerts("BTCEUR") == []


async def test_alert_already_fired_in_database_is_not_fired_again(
    alert_service, market_service, manager
):
    alert = await create_alert(alert_service, "75000", "above")
    await feed(market_service, make_ticker("75001"))
    assert len(triggered_messages(manager)) == 1

    # Simulate stale memory (e.g. another trigger in flight): the atomic UPDATE hits 0 rows.
    alert_service._active["BTCEUR"] = [alert]
    await feed(market_service, make_ticker("75002", seconds=1))

    assert len(triggered_messages(manager)) == 1


async def test_fired_alert_stays_off_after_restart(
    alert_service, market_service, manager, session_factory
):
    await create_alert(alert_service, "75000", "above")
    await feed(market_service, make_ticker("75001"))

    restarted = AlertService(session_factory, market_service, manager)
    await restarted.load_active()

    assert restarted.active_alerts("BTCEUR") == []


async def test_created_alert_with_condition_already_met_fires_on_next_tick(
    alert_service, market_service, manager
):
    await feed(market_service, make_ticker("75001"))
    await create_alert(alert_service, "75000", "above")
    assert triggered_messages(manager) == []

    await feed(market_service, make_ticker("75002", seconds=1))

    assert len(triggered_messages(manager)) == 1


async def test_short_spike_fires_even_when_a_normal_price_follows(
    alert_service, market_service, manager
):
    await create_alert(alert_service, "75000", "above")
    gate = asyncio.Event()
    alert_subscription = market_service.events.subscriptions[0]
    handle_alert = alert_subscription.callback

    async def busy_alerts(event):
        await gate.wait()  # e.g. a slow database write
        await handle_alert(event)

    alert_subscription.callback = busy_alerts
    browser_prices = []

    async def browser(event):
        await gate.wait()
        browser_prices.append(event["data"].last_price)

    market_service.subscribe(browser, name="browser_broadcast", policy="latest")

    # Both workers are busy with the first price while the spike and the next price arrive.
    await market_service.handle_ticker(make_ticker("74000"))
    await market_service.handle_ticker(make_ticker("75001", seconds=1))
    await market_service.handle_ticker(make_ticker("74500", seconds=2))
    gate.set()
    await market_service.events.join()

    # The browser only needed the newest price; the alert still saw the spike.
    assert browser_prices == [Decimal("74000"), Decimal("74500")]
    [message] = triggered_messages(manager)
    assert message["data"]["triggered_price"] == "75001"


# ---------- Never fires ----------


async def test_disabled_alert_never_fires(alert_service, market_service, manager):
    alert = await create_alert(alert_service, "75000", "above")
    await alert_service.update(alert.id, AlertUpdate(is_active=False))

    for i in range(5):
        await feed(market_service, make_ticker(f"{75001 + i}", seconds=i))

    assert triggered_messages(manager) == []


async def test_ticker_while_exchange_disconnected_does_not_fire(
    alert_service, market_service, manager
):
    await create_alert(alert_service, "75000", "above")
    market_service.client.status = "reconnecting"

    await feed(market_service, make_ticker("75001"))

    assert triggered_messages(manager) == []
    assert alert_service.active_alerts("BTCEUR") != []


async def test_stale_ticker_does_not_fire(alert_service, market_service, manager):
    ticker = make_ticker("75001")
    await feed(market_service, ticker)
    await create_alert(alert_service, "75000", "above")
    # The exchange connection has been silent for longer than STALE_AFTER_SECONDS.
    market_service.client.last_message_at -= timedelta(seconds=60)

    await alert_service.handle_event({"type": "ticker", "data": ticker})

    assert triggered_messages(manager) == []
    assert alert_service.active_alerts("BTCEUR") != []


async def test_ticker_without_market_data_does_not_fire(alert_service, manager):
    await create_alert(alert_service, "75000", "above")

    # The event never went through MarketDataService, so its freshness is "no_data".
    await alert_service.handle_event({"type": "ticker", "data": make_ticker("75001")})

    assert triggered_messages(manager) == []


# ---------- REST API ----------


def test_create_alert(client):
    response = client.post(
        "/api/alerts",
        json={"symbol": "btc-eur", "target_price": "75000.5", "condition": "above"},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["symbol"] == "BTCEUR"
    assert body["target_price"] == "75000.5"
    assert body["condition"] == "above"
    assert body["is_active"] is True
    assert body["triggered_at"] is None
    assert body["triggered_price"] is None


def test_created_alert_is_loaded_into_memory(client, alert_service):
    client.post(
        "/api/alerts", json={"symbol": "ETHEUR", "target_price": "2000", "condition": "below"}
    )

    [alert] = alert_service.active_alerts("ETHEUR")
    assert alert.target_price == Decimal("2000")


@pytest.mark.parametrize(
    "payload",
    [
        {"symbol": "BTCEUR", "target_price": "-1", "condition": "above"},
        {"symbol": "BTCEUR", "target_price": "0", "condition": "above"},
        {"symbol": "BTCEUR", "target_price": "1.123456789", "condition": "above"},
        {"symbol": "BTCEUR", "target_price": "NaN", "condition": "above"},
        {"symbol": "BTCEUR", "target_price": "75000", "condition": "sideways"},
        {"symbol": "DOGEEUR", "target_price": "75000", "condition": "above"},
        {"symbol": "BTCEUR", "condition": "above"},
    ],
)
def test_invalid_alert_returns_422(client, payload):
    assert client.post("/api/alerts", json=payload).status_code == 422
    assert client.get("/api/alerts").json() == []


def test_list_alerts_filters_active(client):
    first = client.post(
        "/api/alerts", json={"symbol": "BTCEUR", "target_price": "1", "condition": "below"}
    ).json()
    second = client.post(
        "/api/alerts", json={"symbol": "SOLEUR", "target_price": "100", "condition": "above"}
    ).json()
    client.patch(f"/api/alerts/{first['id']}", json={"is_active": False})

    assert [a["id"] for a in client.get("/api/alerts").json()] == [second["id"], first["id"]]
    assert [a["id"] for a in client.get("/api/alerts?active=true").json()] == [second["id"]]


async def test_patch_reenables_triggered_alert(client, alert_service, market_service, manager):
    created = client.post(
        "/api/alerts", json={"symbol": "BTCEUR", "target_price": "75000", "condition": "above"}
    ).json()
    await feed(market_service, make_ticker("75001"))
    triggered = client.get("/api/alerts").json()[0]
    assert triggered["is_active"] is False
    assert triggered["triggered_at"] is not None

    response = client.patch(f"/api/alerts/{created['id']}", json={"is_active": True})

    assert response.status_code == 200
    body = response.json()
    assert body["is_active"] is True
    assert body["triggered_at"] is None
    assert body["triggered_price"] is None
    # Back in memory, so it can fire once more.
    await feed(market_service, make_ticker("75002", seconds=1))
    assert len(triggered_messages(manager)) == 2


def test_patch_changes_target_price(client, alert_service):
    created = client.post(
        "/api/alerts", json={"symbol": "BTCEUR", "target_price": "75000", "condition": "above"}
    ).json()

    response = client.patch(f"/api/alerts/{created['id']}", json={"target_price": "80000.25"})

    assert response.status_code == 200
    assert response.json()["target_price"] == "80000.25"
    assert alert_service.active_alerts("BTCEUR")[0].target_price == Decimal("80000.25")


def test_patch_rejects_invalid_target_price(client):
    created = client.post(
        "/api/alerts", json={"symbol": "BTCEUR", "target_price": "75000", "condition": "above"}
    ).json()

    response = client.patch(f"/api/alerts/{created['id']}", json={"target_price": "-5"})

    assert response.status_code == 422


def test_delete_alert(client, alert_service):
    created = client.post(
        "/api/alerts", json={"symbol": "BTCEUR", "target_price": "75000", "condition": "above"}
    ).json()

    response = client.delete(f"/api/alerts/{created['id']}")

    assert response.status_code == 204
    assert response.content == b""
    assert client.get("/api/alerts").json() == []
    assert alert_service.active_alerts("BTCEUR") == []


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [("patch", {"json": {"is_active": True}}), ("delete", {})],
)
def test_missing_alert_returns_404(client, method, kwargs):
    assert getattr(client, method)("/api/alerts/999", **kwargs).status_code == 404


# ---------- Fired alerts of a pair in a period (chart markers) ----------

# 2025-10-13T18:40:00Z in UTC milliseconds, the same moment as START.
START_MS = 1_760_380_800_000


async def add_fired_alert(
    session_factory,
    triggered_at: datetime | None,
    symbol: str = "BTCEUR",
    condition: str = "above",
    is_active: bool = False,
) -> int:
    alert = PriceAlert(
        symbol=symbol,
        target_price=Decimal("75000"),
        condition=condition,
        is_active=is_active,
        triggered_at=triggered_at,
        triggered_price=None if triggered_at is None else Decimal("75010.5"),
    )
    async with session_factory() as session:
        session.add(alert)
        await session.commit()
    return alert.id


def fired_ids(client, **params) -> list[int]:
    response = client.get("/api/alerts", params=params)
    assert response.status_code == 200, response.text
    return [alert["id"] for alert in response.json()]


async def test_fired_alerts_filter_by_pair_and_period_oldest_first(client, session_factory):
    late = await add_fired_alert(session_factory, START + timedelta(minutes=2))
    early = await add_fired_alert(session_factory, START + timedelta(minutes=1), condition="below")
    await add_fired_alert(session_factory, START + timedelta(minutes=1), symbol="SOLEUR")
    await add_fired_alert(session_factory, START - timedelta(minutes=1))
    await add_fired_alert(session_factory, START + timedelta(hours=1))
    await add_fired_alert(session_factory, None, is_active=True)

    ids = fired_ids(
        client,
        symbol="btc-eur",
        triggered_from_ms=START_MS,
        triggered_to_ms=START_MS + 10 * 60_000,
    )

    assert ids == [early, late]


async def test_fired_alerts_without_end_include_everything_after_start(client, session_factory):
    await add_fired_alert(session_factory, START - timedelta(seconds=1))
    first = await add_fired_alert(session_factory, START + timedelta(days=1))
    second = await add_fired_alert(session_factory, START + timedelta(days=2))
    await add_fired_alert(session_factory, None, is_active=True)

    assert fired_ids(client, symbol="BTCEUR", triggered_from_ms=START_MS) == [first, second]


async def test_fired_alerts_period_bounds_are_inclusive_to_the_millisecond(client, session_factory):
    at_start = await add_fired_alert(session_factory, START)
    # 999 µs into the last millisecond still belongs to triggered_to_ms.
    at_end = await add_fired_alert(session_factory, START + timedelta(seconds=1, microseconds=999))
    await add_fired_alert(session_factory, START - timedelta(microseconds=1))
    await add_fired_alert(session_factory, START + timedelta(seconds=1, milliseconds=1))

    ids = fired_ids(
        client, symbol="BTCEUR", triggered_from_ms=START_MS, triggered_to_ms=START_MS + 1000
    )

    assert ids == [at_start, at_end]


async def test_fired_alerts_with_equal_bounds_return_that_millisecond(client, session_factory):
    exact = await add_fired_alert(session_factory, START + timedelta(microseconds=500))

    ids = fired_ids(client, symbol="BTCEUR", triggered_from_ms=START_MS, triggered_to_ms=START_MS)

    assert ids == [exact]


async def test_fired_alerts_at_the_same_moment_keep_creation_order(client, session_factory):
    first = await add_fired_alert(session_factory, START)
    second = await add_fired_alert(session_factory, START, condition="below")

    assert fired_ids(client, symbol="BTCEUR", triggered_from_ms=START_MS) == [first, second]


async def test_fired_alerts_period_returns_full_alert(client, session_factory):
    await add_fired_alert(session_factory, START)

    [alert] = client.get(
        "/api/alerts", params={"symbol": "BTCEUR", "triggered_from_ms": START_MS}
    ).json()

    assert alert["condition"] == "above"
    assert alert["triggered_price"] == "75010.5"
    assert alert["display_symbol"] == "BTC/EUR"


def test_fired_alerts_from_after_to_returns_422(client):
    response = client.get(
        "/api/alerts",
        params={"symbol": "BTCEUR", "triggered_from_ms": 2, "triggered_to_ms": 1},
    )

    assert response.status_code == 422
    assert "triggered_from_ms" in response.json()["detail"]


@pytest.mark.parametrize(
    "params",
    [
        {"triggered_from_ms": "abc"},
        {"triggered_to_ms": "1.5"},
        {"triggered_from_ms": -1},
        # Past datetime's year 9999, which would otherwise overflow into a 500.
        {"triggered_to_ms": 253_402_300_800_000},
    ],
)
def test_fired_alerts_invalid_time_returns_422(client, params):
    assert client.get("/api/alerts", params={"symbol": "BTCEUR", **params}).status_code == 422


def test_fired_alerts_at_the_largest_time_do_not_fail(client):
    response = client.get(
        "/api/alerts",
        params={"triggered_from_ms": 0, "triggered_to_ms": 253_402_300_799_999},
    )

    assert response.status_code == 200


def test_alerts_of_unknown_symbol_return_404(client):
    assert client.get("/api/alerts", params={"symbol": "DOGEEUR"}).status_code == 404


async def test_symbol_alone_filters_by_pair_and_keeps_order(client, session_factory):
    first = await add_fired_alert(session_factory, None, is_active=True)
    await add_fired_alert(session_factory, None, symbol="SOLEUR", is_active=True)
    fired = await add_fired_alert(session_factory, START)

    assert fired_ids(client, symbol="BTCEUR") == [fired, first]


async def test_list_without_new_parameters_is_unchanged(client, session_factory):
    active = await add_fired_alert(session_factory, None, is_active=True)
    fired = await add_fired_alert(session_factory, START, symbol="SOLEUR")
    disabled = await add_fired_alert(session_factory, None, symbol="ETHEUR")

    # Every alert, newest first, whether it fired or not.
    assert fired_ids(client) == [disabled, fired, active]
    assert fired_ids(client, active="false") == [disabled, fired]


# ---------- Checking an alert before creating it ----------


def check_alert(client, target: str, condition: str) -> dict[str, Any]:
    response = client.post(
        "/api/alerts/check",
        json={"symbol": "BTCEUR", "target_price": target, "condition": condition},
    )
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize(
    ("target", "condition", "expected"),
    [
        ("60000", "above", True),
        ("70120", "above", True),
        ("80000", "above", False),
        ("80000", "below", True),
        ("70120", "below", True),
        ("60000", "below", False),
    ],
)
async def test_check_tells_whether_condition_is_already_met(
    client, market_service, target, condition, expected
):
    await feed(market_service, make_ticker("70120"))

    body = check_alert(client, target, condition)

    assert body == {"already_met": expected, "current_price": "70120", "freshness": "live"}


async def test_check_with_stale_price_is_null(client, market_service):
    await feed(market_service, make_ticker("70120"))
    market_service.client.last_message_at -= timedelta(seconds=60)

    body = check_alert(client, "60000", "above")

    assert body == {"already_met": None, "current_price": "70120", "freshness": "stale"}


def test_check_without_market_data_is_null(client):
    body = check_alert(client, "60000", "above")

    assert body == {"already_met": None, "current_price": None, "freshness": "no_data"}


async def test_check_creates_no_alert(client, market_service, alert_service):
    await feed(market_service, make_ticker("70120"))

    check_alert(client, "60000", "above")
    check_alert(client, "80000", "above")

    assert client.get("/api/alerts").json() == []
    assert alert_service.active_count() == 0


def test_check_rejects_invalid_alert(client):
    response = client.post(
        "/api/alerts/check", json={"symbol": "BTCEUR", "target_price": "0", "condition": "above"}
    )

    assert response.status_code == 422


# ---------- HTMX partials ----------


def test_alerts_partial_lists_sections(client):
    html = client.get("/partials/alerts").text

    assert "Aktivni" in html
    assert "Okinuti" in html
    assert "Nema aktivnih alerta." in html


def test_create_alert_through_partial(client, alert_service):
    response = client.post(
        "/partials/alerts",
        data={"symbol": "BTCEUR", "condition": "above", "target_price": "75000"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "BTC/EUR" in response.text
    assert "iznad" in response.text
    assert "75000 EUR" in response.text
    assert len(alert_service.active_alerts("BTCEUR")) == 1


def test_invalid_partial_form_shows_error_and_creates_nothing(client):
    response = client.post(
        "/partials/alerts",
        data={"symbol": "DOGEEUR", "condition": "above", "target_price": "-1"},
    )

    assert "Neispravan alert" in response.text
    assert client.get("/api/alerts").json() == []


def alert_ids_in(html: str) -> list[int]:
    return [int(part.split('"')[0]) for part in html.split('data-alert-id="')[1:]]


async def test_partial_for_one_pair_lists_only_that_pair(client, session_factory):
    btc = await add_fired_alert(session_factory, None, is_active=True)
    await add_fired_alert(session_factory, None, symbol="ETHEUR", is_active=True)

    response = client.get("/partials/alerts", params={"pair": "btc-eur"})

    assert response.status_code == 200
    assert alert_ids_in(response.text) == [btc]
    assert "Poslednji okinuti" in response.text


async def test_partial_for_one_pair_shows_latest_ten_fired(client, session_factory):
    # Inserted newest first, so the id order differs from the triggered_at order.
    fired = [
        await add_fired_alert(session_factory, START - timedelta(minutes=minutes))
        for minutes in range(12)
    ]

    html = client.get("/partials/alerts", params={"pair": "BTCEUR"}).text

    assert alert_ids_in(html) == fired[:10]


def test_partial_for_unknown_pair_is_404(client):
    assert client.get("/partials/alerts", params={"pair": "XRPEUR"}).status_code == 404


async def test_partial_buttons_keep_the_pair_scope(client, session_factory):
    alert_id = await add_fired_alert(session_factory, None, is_active=True)

    scoped = client.get("/partials/alerts", params={"pair": "BTCEUR"}).text
    full = client.get("/partials/alerts").text

    assert f'hx-post="/partials/alerts/{alert_id}/toggle?pair=BTCEUR"' in scoped
    assert f'hx-delete="/partials/alerts/{alert_id}?pair=BTCEUR"' in scoped
    assert f'hx-post="/partials/alerts/{alert_id}/toggle"' in full
    assert f'hx-delete="/partials/alerts/{alert_id}"' in full


def test_create_through_partial_for_one_pair_returns_that_pair(client, alert_service):
    client.post(
        "/partials/alerts",
        data={"symbol": "ETHEUR", "condition": "above", "target_price": "3000"},
    )

    response = client.post(
        "/partials/alerts?pair=BTCEUR",
        data={"symbol": "BTCEUR", "condition": "below", "target_price": "60000"},
    )

    assert response.status_code == 200
    assert "60000 EUR" in response.text
    assert "ETH/EUR" not in response.text
    assert len(alert_service.active_alerts("BTCEUR")) == 1


async def test_toggle_through_partial_turns_alert_off_and_on(client, alert_service):
    alert = await create_alert(alert_service, "75000", "above")

    off = client.post(f"/partials/alerts/{alert.id}/toggle")
    assert off.status_code == 200
    assert "Isključeni" in off.text
    assert alert_service.active_alerts("BTCEUR") == []

    client.post(f"/partials/alerts/{alert.id}/toggle")
    assert [a.id for a in alert_service.active_alerts("BTCEUR")] == [alert.id]


async def test_toggle_through_partial_rearms_a_fired_alert(client, alert_service, session_factory):
    alert_id = await add_fired_alert(session_factory, START)

    client.post(f"/partials/alerts/{alert_id}/toggle")

    alert = await load_alert(session_factory, alert_id)
    assert alert.is_active is True
    assert alert.triggered_at is None


async def test_toggle_through_partial_respects_active_limit(
    client, alert_service, session_factory, monkeypatch
):
    alert_id = await add_fired_alert(session_factory, None)
    monkeypatch.setattr(alert_service, "active_count", lambda: 50)

    response = client.post(f"/partials/alerts/{alert_id}/toggle")

    assert "Najviše 50 aktivnih alerta" in response.text
    assert (await load_alert(session_factory, alert_id)).is_active is False


async def test_delete_through_partial(client, alert_service):
    alert = await create_alert(alert_service, "75000", "above")

    response = client.delete(f"/partials/alerts/{alert.id}?pair=BTCEUR")

    assert response.status_code == 200
    assert "Nema aktivnih alerta." in response.text
    assert client.get("/api/alerts").json() == []


def test_toggle_and_delete_of_missing_alert_just_render_the_list(client):
    assert client.post("/partials/alerts/999/toggle").status_code == 200
    assert client.delete("/partials/alerts/999").status_code == 200


# ---------- Deadline (expires_at) ----------


def in_future(**delta: float) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


async def add_alert_expiring(
    session_factory,
    alert_service: AlertService,
    expires_at: datetime,
    is_active: bool = True,
    triggered_at: datetime | None = None,
) -> int:
    """Stored directly, since the API rejects a deadline that has already passed."""
    alert = PriceAlert(
        symbol="BTCEUR",
        target_price=Decimal("75000"),
        condition="above",
        is_active=is_active,
        triggered_at=triggered_at,
        triggered_price=None if triggered_at is None else Decimal("75010.5"),
        expires_at=expires_at,
    )
    async with session_factory() as session:
        session.add(alert)
        await session.commit()
    await alert_service.load_active()
    return alert.id


def expired_messages(manager: RecordingManager) -> list[dict[str, Any]]:
    return [m for m in manager.messages if m["type"] == "alert_expired"]


ALERT_BODY = {"symbol": "BTCEUR", "target_price": "75000", "condition": "above"}


def test_create_alert_with_deadline(client):
    response = client.post("/api/alerts", json={**ALERT_BODY, "expires_at": in_future(days=7)})

    assert response.status_code == 201
    body = response.json()
    assert body["expires_at"].endswith("Z")
    assert body["status"] == "active"


def test_create_alert_without_deadline_never_expires(client):
    body = client.post("/api/alerts", json=ALERT_BODY).json()

    assert body["expires_at"] is None
    assert body["status"] == "active"


def test_deadline_in_another_zone_is_stored_in_utc(client):
    deadline = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)
    local = deadline.astimezone(timezone(timedelta(hours=2))).isoformat()

    body = client.post("/api/alerts", json={**ALERT_BODY, "expires_at": local}).json()

    assert datetime.fromisoformat(body["expires_at"]) == deadline


@pytest.mark.parametrize(
    "expires_at",
    [
        (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        (datetime.now(UTC) + timedelta(days=366)).isoformat(),
        # Without a zone the moment is ambiguous.
        (datetime.now(UTC) + timedelta(days=1)).replace(tzinfo=None).isoformat(),
        "sutra",
    ],
    ids=["past", "over-a-year", "no-zone", "not-a-time"],
)
def test_invalid_deadline_returns_422(client, expires_at):
    response = client.post("/api/alerts", json={**ALERT_BODY, "expires_at": expires_at})

    assert response.status_code == 422
    assert client.get("/api/alerts").json() == []


def test_deadline_just_under_a_year_is_accepted(client):
    response = client.post(
        "/api/alerts", json={**ALERT_BODY, "expires_at": in_future(days=364, hours=23)}
    )

    assert response.status_code == 201


async def test_expire_due_turns_off_expired_alert(alert_service, session_factory, manager, client):
    expired_id = await add_alert_expiring(
        session_factory, alert_service, datetime.now(UTC) - timedelta(seconds=1)
    )
    future_id = await add_alert_expiring(
        session_factory, alert_service, datetime.now(UTC) + timedelta(hours=1)
    )

    expired = await alert_service.expire_due()

    assert [alert.id for alert in expired] == [expired_id]
    assert (await load_alert(session_factory, expired_id)).is_active is False
    assert [a.id for a in alert_service.active_alerts("BTCEUR")] == [future_id]
    [message] = expired_messages(manager)
    assert message["data"]["id"] == expired_id
    assert message["data"]["status"] == "expired"
    statuses = {a["id"]: a["status"] for a in client.get("/api/alerts").json()}
    assert statuses == {expired_id: "expired", future_id: "active"}


async def test_expire_due_without_due_alerts_sends_nothing(alert_service, manager):
    await create_alert(alert_service, "75000", "above")

    assert await alert_service.expire_due() == []
    assert manager.messages == []


async def test_expired_alert_never_fires_even_before_the_task_runs(
    alert_service, market_service, session_factory, manager
):
    alert_id = await add_alert_expiring(
        session_factory, alert_service, datetime.now(UTC) - timedelta(seconds=1)
    )

    await feed(market_service, make_ticker("80000"))

    assert triggered_messages(manager) == []
    alert = await load_alert(session_factory, alert_id)
    assert alert.triggered_at is None


async def test_alert_with_future_deadline_still_fires(
    alert_service, market_service, session_factory, manager
):
    await add_alert_expiring(session_factory, alert_service, datetime.now(UTC) + timedelta(hours=1))

    await feed(market_service, make_ticker("80000"))

    assert len(triggered_messages(manager)) == 1


async def test_fired_alert_never_becomes_expired(
    alert_service, market_service, session_factory, manager, client
):
    alert_id = await add_alert_expiring(
        session_factory, alert_service, datetime.now(UTC) + timedelta(hours=1)
    )
    await feed(market_service, make_ticker("80000"))
    # The deadline passes after the alert fired.
    async with session_factory() as session:
        alert = await session.get(PriceAlert, alert_id)
        alert.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    assert await alert_service.expire_due() == []
    assert expired_messages(manager) == []
    [body] = client.get("/api/alerts").json()
    assert body["status"] == "triggered"


async def test_run_expiry_expires_on_each_interval(alert_service, session_factory, manager):
    await add_alert_expiring(
        session_factory, alert_service, datetime.now(UTC) - timedelta(seconds=1)
    )

    task = asyncio.create_task(alert_service.run_expiry(interval_seconds=0.01))
    try:
        for _ in range(100):
            if expired_messages(manager):
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()

    assert len(expired_messages(manager)) == 1


def test_patch_changes_deadline(client, alert_service):
    created = client.post("/api/alerts", json=ALERT_BODY).json()
    deadline = in_future(days=3)

    response = client.patch(f"/api/alerts/{created['id']}", json={"expires_at": deadline})

    assert response.status_code == 200
    assert datetime.fromisoformat(response.json()["expires_at"]) == datetime.fromisoformat(deadline)


def test_patch_removes_deadline_with_null(client):
    created = client.post(
        "/api/alerts", json={**ALERT_BODY, "expires_at": in_future(days=3)}
    ).json()

    response = client.patch(f"/api/alerts/{created['id']}", json={"expires_at": None})

    assert response.status_code == 200
    assert response.json()["expires_at"] is None


def test_patch_without_deadline_keeps_it(client):
    created = client.post(
        "/api/alerts", json={**ALERT_BODY, "expires_at": in_future(days=3)}
    ).json()

    response = client.patch(f"/api/alerts/{created['id']}", json={"target_price": "76000"})

    assert response.json()["expires_at"] == created["expires_at"]


def test_patch_rejects_past_deadline(client):
    created = client.post("/api/alerts", json=ALERT_BODY).json()

    response = client.patch(
        f"/api/alerts/{created['id']}",
        json={"expires_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat()},
    )

    assert response.status_code == 422


async def test_patch_cannot_reenable_expired_alert_without_new_deadline(
    client, alert_service, session_factory
):
    alert_id = await add_alert_expiring(
        session_factory, alert_service, datetime.now(UTC) - timedelta(seconds=1), is_active=False
    )

    response = client.patch(f"/api/alerts/{alert_id}", json={"is_active": True})

    assert response.status_code == 422
    assert "postavi novi rok" in response.json()["detail"]
    assert (await load_alert(session_factory, alert_id)).is_active is False


@pytest.mark.parametrize("deadline", [None, "future"], ids=["deadline-removed", "new-deadline"])
async def test_patch_reenables_expired_alert_with_new_or_no_deadline(
    client, alert_service, session_factory, market_service, manager, deadline
):
    alert_id = await add_alert_expiring(
        session_factory, alert_service, datetime.now(UTC) - timedelta(seconds=1), is_active=False
    )
    expires_at = None if deadline is None else in_future(days=1)

    response = client.patch(
        f"/api/alerts/{alert_id}", json={"is_active": True, "expires_at": expires_at}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "active"
    await feed(market_service, make_ticker("80000"))
    assert len(triggered_messages(manager)) == 1


async def test_patch_cannot_reenable_fired_alert_past_its_deadline(
    client, alert_service, session_factory
):
    alert_id = await add_alert_expiring(
        session_factory,
        alert_service,
        datetime.now(UTC) - timedelta(seconds=1),
        is_active=False,
        triggered_at=START,
    )

    response = client.patch(f"/api/alerts/{alert_id}", json={"is_active": True})

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("expires_in", "delta"),
    [("24h", timedelta(hours=24)), ("7d", timedelta(days=7)), ("30d", timedelta(days=30))],
)
def test_create_through_partial_with_preset_deadline(client, expires_in, delta):
    before = datetime.now(UTC)

    client.post(
        "/partials/alerts",
        data={
            "symbol": "BTCEUR",
            "condition": "above",
            "target_price": "75000",
            "expires_in": expires_in,
        },
    )

    [alert] = client.get("/api/alerts").json()
    expires_at = datetime.fromisoformat(alert["expires_at"])
    assert before + delta <= expires_at <= datetime.now(UTC) + delta


def test_create_through_partial_with_date(client):
    deadline = in_future(days=10)

    html = client.post(
        "/partials/alerts",
        data={
            "symbol": "BTCEUR",
            "condition": "above",
            "target_price": "75000",
            "expires_in": "date",
            "expires_at": deadline,
        },
    ).text

    assert "Ističe za 9 dana" in html or "Ističe za 10 dana" in html
    [alert] = client.get("/api/alerts").json()
    assert datetime.fromisoformat(alert["expires_at"]) == datetime.fromisoformat(deadline)


@pytest.mark.parametrize(
    "fields",
    [
        {"expires_in": "date", "expires_at": ""},
        {"expires_in": "date", "expires_at": "2020-01-01T00:00:00Z"},
        {"expires_in": "5y"},
    ],
    ids=["date-missing", "date-in-past", "unknown-choice"],
)
def test_partial_with_invalid_deadline_shows_error(client, fields):
    html = client.post(
        "/partials/alerts",
        data={"symbol": "BTCEUR", "condition": "above", "target_price": "75000", **fields},
    ).text

    assert "Neispravan rok" in html
    assert client.get("/api/alerts").json() == []


async def test_partial_lists_expired_alerts_separately(client, alert_service, session_factory):
    alert_id = await add_alert_expiring(
        session_factory, alert_service, datetime.now(UTC) - timedelta(seconds=1), is_active=False
    )

    html = client.get("/partials/alerts").text

    assert "Istekli" in html
    assert "Istekao" in html
    assert "Uključi bez roka" in html
    assert alert_ids_in(html) == [alert_id]


async def test_toggle_through_partial_reenables_expired_alert_without_deadline(
    client, alert_service, session_factory
):
    alert_id = await add_alert_expiring(
        session_factory, alert_service, datetime.now(UTC) - timedelta(seconds=1), is_active=False
    )

    client.post(f"/partials/alerts/{alert_id}/toggle")

    alert = await load_alert(session_factory, alert_id)
    assert alert.is_active is True
    assert alert.expires_at is None


@pytest.mark.parametrize(
    ("left", "text"),
    [
        (timedelta(days=3, hours=5), "Ističe za 3 dana"),
        (timedelta(days=1), "Ističe za 1 dan"),
        (timedelta(days=21), "Ističe za 21 dan"),
        (timedelta(days=11), "Ističe za 11 dana"),
        (timedelta(hours=5, minutes=59), "Ističe za 5 h"),
        (timedelta(minutes=2), "Ističe za 2 min"),
        (timedelta(seconds=30), "Ističe za manje od minuta"),
    ],
)
def test_expires_in_text(left, text):
    assert expires_in_text(START + left, now=START) == text
