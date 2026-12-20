from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_connection_manager, get_market_service
from app.config import Settings
from app.database import Base, backfill_watchlist_positions, get_session
from app.main import app
from app.models import WatchlistItem
from app.services.market_data_service import MarketDataService
from app.websocket.manager import ConnectionManager


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    # In-memory SQLite (StaticPool: one shared connection), so tests never touch
    # data/changewatch.db. Each request still gets its own session, like in the app.
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def lifespan_starts(monkeypatch):
    """Fail loudly if anything starts a real MarketDataService (and so a Binance connection)."""
    starts = []

    async def forbidden_start(self):
        starts.append(self)
        raise AssertionError("Tests must not start the real Binance connection")

    monkeypatch.setattr(MarketDataService, "start", forbidden_start)
    return starts


class RecordingManager(ConnectionManager):
    """Keeps every broadcast message, so tests can check them without a WebSocket."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[dict] = []

    async def broadcast(self, message: dict) -> None:
        self.messages.append(message)
        await super().broadcast(message)


@pytest.fixture
def manager() -> RecordingManager:
    return RecordingManager()


@pytest.fixture
def client(session_factory, lifespan_starts, manager):
    market_service = MarketDataService(Settings(_env_file=None))  # never started

    async def test_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    original_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_market_service] = lambda: market_service
    app.dependency_overrides[get_connection_manager] = lambda: manager
    app.dependency_overrides[get_session] = test_session
    # No `with` block: the lifespan (real Binance client, real database) does not start.
    yield TestClient(app)
    app.dependency_overrides.clear()
    app.dependency_overrides.update(original_overrides)
    assert lifespan_starts == []


def symbols(client) -> list[str]:
    return [item["symbol"] for item in client.get("/api/watchlist").json()]


def test_empty_watchlist(client):
    response = client.get("/api/watchlist")

    assert response.status_code == 200
    assert response.json() == []


def test_add_pair(client):
    response = client.post("/api/watchlist", json={"symbol": "btc-eur"})

    assert response.status_code == 201
    body = response.json()
    assert body["symbol"] == "BTCEUR"
    assert body["id"] > 0
    assert body["created_at"]


def add(client, *pairs: str) -> None:
    for symbol in pairs:
        assert client.post("/api/watchlist", json={"symbol": symbol}).status_code == 201


def test_list_keeps_insertion_order(client):
    for symbol in ["SOLEUR", "BTCEUR", "ETHEUR"]:
        client.post("/api/watchlist", json={"symbol": symbol})

    assert symbols(client) == ["SOLEUR", "BTCEUR", "ETHEUR"]


async def test_duplicate_returns_409_and_keeps_one_row(client, session_factory):
    assert client.post("/api/watchlist", json={"symbol": "BTCEUR"}).status_code == 201

    response = client.post("/api/watchlist", json={"symbol": "btceur"})

    assert response.status_code == 409
    assert response.json()["detail"] == "Par je već u watchlist-i"
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(WatchlistItem))
    assert count == 1


async def test_database_rejects_duplicate_symbol(session):
    # The last line of defence: even without the API, the table refuses a second row.
    session.add(WatchlistItem(symbol="BTCEUR"))
    await session.commit()

    session.add(WatchlistItem(symbol="BTCEUR"))
    with pytest.raises(IntegrityError):
        await session.commit()


@pytest.mark.parametrize("payload", [{"symbol": "DOGEEUR"}, {"symbol": ""}, {}])
def test_invalid_symbol_returns_422(client, payload):
    assert client.post("/api/watchlist", json=payload).status_code == 422
    assert symbols(client) == []


def test_delete_pair(client):
    client.post("/api/watchlist", json={"symbol": "BTCEUR"})
    client.post("/api/watchlist", json={"symbol": "SOLEUR"})

    response = client.delete("/api/watchlist/btceur")

    assert response.status_code == 204
    assert response.content == b""
    assert symbols(client) == ["SOLEUR"]


def test_delete_missing_pair_returns_404(client):
    assert client.delete("/api/watchlist/ETHEUR").status_code == 404


def test_delete_unknown_symbol_returns_404(client):
    assert client.delete("/api/watchlist/DOGEEUR").status_code == 404


async def test_new_session_sees_saved_pair(client, session_factory):
    client.post("/api/watchlist", json={"symbol": "SOLEUR"})

    # A fresh session, like after a server restart, reads the row back from the database.
    async with session_factory() as session:
        saved = (await session.scalars(select(WatchlistItem))).all()

    assert [item.symbol for item in saved] == ["SOLEUR"]


# ---------- Manual order ----------


async def test_list_follows_position_not_insertion(client, session_factory):
    add(client, "BTCEUR", "ETHEUR", "SOLEUR")
    async with session_factory() as session:
        items = {item.symbol: item for item in await session.scalars(select(WatchlistItem))}
        items["SOLEUR"].position, items["BTCEUR"].position = 0, 5
        await session.commit()

    assert symbols(client) == ["SOLEUR", "ETHEUR", "BTCEUR"]


def test_added_pair_goes_to_the_end(client):
    add(client, "BTCEUR", "ETHEUR")
    client.put("/api/watchlist/order", json={"symbols": ["ETHEUR", "BTCEUR"]})

    add(client, "SOLEUR")

    assert symbols(client) == ["ETHEUR", "BTCEUR", "SOLEUR"]


def test_reorder_saves_the_new_order(client, manager):
    add(client, "BTCEUR", "ETHEUR", "SOLEUR")

    response = client.put("/api/watchlist/order", json={"symbols": ["sol-eur", "BTCEUR", "ETHEUR"]})

    assert response.status_code == 200
    assert [item["symbol"] for item in response.json()] == ["SOLEUR", "BTCEUR", "ETHEUR"]
    assert symbols(client) == ["SOLEUR", "BTCEUR", "ETHEUR"]
    assert manager.messages == [
        {"type": "watchlist_updated", "data": {"symbols": ["SOLEUR", "BTCEUR", "ETHEUR"]}}
    ]


@pytest.mark.parametrize(
    ("order", "reason"),
    [
        (["BTCEUR", "ETHEUR"], "missing pair"),
        (["BTCEUR", "ETHEUR", "SOLEUR", "ADAEUR"], "pair not on the watchlist"),
        (["BTCEUR", "ETHEUR", "SOLEUR", "btceur"], "duplicate"),
        (["BTCEUR", "ETHEUR", "DOGEEUR"], "unsupported pair"),
        ([], "empty list"),
    ],
)
def test_invalid_order_returns_422_and_changes_nothing(client, manager, order, reason):
    add(client, "BTCEUR", "ETHEUR", "SOLEUR")

    response = client.put("/api/watchlist/order", json={"symbols": order})

    assert response.status_code == 422, reason
    assert symbols(client) == ["BTCEUR", "ETHEUR", "SOLEUR"]
    assert manager.messages == []


def test_order_of_an_empty_watchlist_is_an_empty_list(client):
    assert client.put("/api/watchlist/order", json={"symbols": []}).status_code == 200


def test_delete_keeps_the_order_of_the_rest(client):
    add(client, "BTCEUR", "ETHEUR", "SOLEUR", "ADAEUR")
    client.put("/api/watchlist/order", json={"symbols": ["ADAEUR", "SOLEUR", "ETHEUR", "BTCEUR"]})

    client.delete("/api/watchlist/SOLEUR")
    add(client, "SOLEUR")

    assert symbols(client) == ["ADAEUR", "ETHEUR", "BTCEUR", "SOLEUR"]
    # A gap left by the deletion does not stop a later reorder.
    order = ["BTCEUR", "SOLEUR", "ETHEUR", "ADAEUR"]
    assert client.put("/api/watchlist/order", json={"symbols": order}).status_code == 200
    assert symbols(client) == order


async def test_backfill_orders_old_rows_by_created_at(session_factory):
    async with session_factory() as session:
        session.add_all(
            [
                WatchlistItem(symbol="ETHEUR", position=0),
                WatchlistItem(symbol="SOLEUR", created_at=datetime(2026, 10, 2, tzinfo=UTC)),
                WatchlistItem(symbol="BTCEUR", created_at=datetime(2026, 10, 1, tzinfo=UTC)),
            ]
        )
        await session.commit()

    async with session_factory() as session:
        connection = await session.connection()
        await connection.run_sync(backfill_watchlist_positions)
        # Running it again changes nothing.
        await connection.run_sync(backfill_watchlist_positions)
        await session.commit()
        rows = await session.execute(select(WatchlistItem.symbol, WatchlistItem.position))
    assert dict(rows.all()) == {"ETHEUR": 0, "BTCEUR": 1, "SOLEUR": 2}
