from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_paper_service
from app.api.rate_limit import write_limiter
from app.config import Settings
from app.database import Base
from app.main import app
from app.models import Trade
from app.schemas.market import MarketTicker
from app.services.exchange_client import datetime_to_ms
from app.services.market_data_service import MarketDataService
from app.services.paper_trading_service import PaperTradingService
from tests.test_openapi import assert_errors_match, over_limit

BUY = {"symbol": "BTCEUR", "side": "buy", "amount_eur": "1000"}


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
def settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture
async def market_service(settings) -> MarketDataService:
    # Never started, so there is no Binance connection; the ticker is fed in directly.
    service = MarketDataService(settings)
    service.client.status = "connected"
    service.client.last_message_at = datetime.now(UTC)
    await service.handle_ticker(
        MarketTicker(
            symbol="BTCEUR",
            display_symbol="BTC/EUR",
            last_price=Decimal("49950"),
            bid_price=Decimal("49900"),
            ask_price=Decimal("50000"),
            spread_percent=Decimal("0.200"),
            event_time=datetime.now(UTC),
        )
    )
    return service


@pytest.fixture
def client(session_factory, market_service, settings):
    paper = PaperTradingService(session_factory, market_service, settings)
    original_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_paper_service] = lambda: paper
    # No `with` block: the lifespan (real Binance client, real database) does not start.
    yield TestClient(app)
    app.dependency_overrides.clear()
    app.dependency_overrides.update(original_overrides)


def order(client: TestClient, **body: Any) -> Response:
    return client.post("/api/paper/orders/market", json={**BUY, **body})


def test_market_buy_returns_201_with_trade_and_account(client):
    response = order(client)

    assert response.status_code == 201
    body = response.json()
    assert body["virtual"] is True
    assert body["trade"]["virtual"] is True
    assert body["account"]["virtual"] is True
    assert body["trade"]["side"] == "buy"
    assert body["trade"]["price"] == "50000"
    assert body["trade"]["price_source"] == "ask"
    # No stepSize loaded here, so the step is 0.00000001 (SPEC 17.4).
    assert body["trade"]["quantity"] == "0.01998001"
    assert body["account"]["cash_balance"] == "9000.00"


def test_market_sell_all(client):
    order(client)

    response = order(client, side="sell", amount_eur=None, all=True)

    assert response.status_code == 201
    assert response.json()["trade"]["price_source"] == "bid"
    assert client.get("/api/paper/positions").json() == {"virtual": True, "items": []}


def test_amount_accepts_a_json_number(client):
    assert order(client, amount_eur=1000).status_code == 201


@pytest.mark.parametrize(
    "body",
    [
        {"symbol": "XRPEUR"},
        {"side": "hold"},
        {"amount_eur": "0"},
        {"amount_eur": "-5"},
        {"amount_eur": "10.001"},
        {"amount_eur": "1000000001"},
        {"amount_eur": "NaN"},
        {"quantity": "0.01"},  # both amount_eur and quantity
        {"amount_eur": None},  # neither
        {"all": True},  # all on a buy
        {"side": "sell", "amount_eur": None},  # neither quantity nor all
        {"side": "sell", "amount_eur": None, "quantity": "0.01", "all": True},
        {"side": "sell", "amount_eur": None, "quantity": "0.000000001"},
    ],
)
def test_invalid_order_is_422(client, body):
    assert order(client, **body).status_code == 422


def test_quantity_below_one_step_is_422(client):
    response = order(client, amount_eur=None, quantity="0.000000001")

    assert response.status_code == 422


def test_business_rule_errors_are_400(client):
    assert order(client, amount_eur="20000").json() == {"detail": "Nedovoljno sredstava"}
    assert order(client, amount_eur="5").json() == {"detail": "Najmanji nalog je 10,00 EUR"}
    sell = order(client, side="sell", amount_eur=None, quantity="1")
    assert sell.status_code == 400


def test_stale_price_is_503(client, market_service):
    market_service.client.last_message_at = datetime.now(UTC) - timedelta(minutes=5)

    response = order(client)

    assert response.status_code == 503
    assert response.json() == {"detail": "Podaci za BTCEUR nisu sveži – nalog nije izvršen"}


def test_preview_does_not_change_the_account(client):
    response = client.post("/api/paper/preview", json=BUY)

    assert response.status_code == 200
    body = response.json()
    assert body["virtual"] is True
    assert (body["price"], body["price_source"], body["quantity"]) == ("50000", "ask", "0.01998001")
    assert (body["fee"], body["cash_change"]) == ("1.00", "-1000.00")
    assert (body["spread_percent"], body["high_spread"]) == ("0.200", False)
    account = client.get("/api/paper/account").json()
    assert account["cash_balance"] == "10000.00"
    assert client.get("/api/paper/trades").json() == {"virtual": True, "items": []}


def test_trades_newest_first(client):
    order(client, amount_eur="100")
    order(client, amount_eur="200")

    items = client.get("/api/paper/trades").json()["items"]
    assert [item["notional"] for item in items] == ["199.80", "99.90"]
    assert len(client.get("/api/paper/trades", params={"limit": 1}).json()["items"]) == 1


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"before_id": "x"}])
def test_trades_bad_query_is_422(client, params):
    assert client.get("/api/paper/trades", params=params).status_code == 422


def test_trades_unknown_symbol_is_404(client):
    assert client.get("/api/paper/trades", params={"symbol": "XRPEUR"}).status_code == 404


def test_reset(client):
    order(client)

    response = client.post("/api/paper/reset", json={"confirm": True})

    assert response.status_code == 200
    assert response.json()["cash_balance"] == "10000.00"
    assert response.json()["virtual"] is True
    assert client.get("/api/paper/trades").json()["items"] == []


@pytest.mark.parametrize("body", [None, {}, {"confirm": False}, {"confirm": "yes"}])
def test_reset_without_confirm_is_422(client, body):
    order(client)

    assert client.post("/api/paper/reset", json=body).status_code == 422
    assert client.get("/api/paper/account").json()["cash_balance"] == "9000.00"


def test_config(client):
    assert client.get("/api/paper/config").json() == {
        "virtual": True,
        "enabled": True,
        "starting_balance": "10000",
        "fee_percent": "0.1",
        "min_order_eur": "10",
    }


@pytest.mark.parametrize("settings", [Settings(_env_file=None, paper_trading_enabled=False)])
def test_switched_off_server_rejects_changes_but_reads(client, settings):
    assert order(client).status_code == 403
    assert client.post("/api/paper/preview", json=BUY).status_code == 403
    assert client.post("/api/paper/reset", json={"confirm": True}).status_code == 403
    assert client.get("/api/paper/account").status_code == 200
    assert client.get("/api/paper/config").json()["enabled"] is False


@pytest.mark.parametrize("settings", [Settings(_env_file=None, paper_trading_enabled=False)])
def test_switched_off_does_not_use_up_the_rate_limit(client, settings):
    for _ in range(write_limiter.max_requests + 1):
        assert order(client).status_code == 403


def test_responses_are_not_cached(client):
    for path in ("/api/paper/account", "/api/paper/positions", "/api/paper/trades"):
        assert client.get(path).headers["cache-control"] == "no-store"


def test_market_order_errors_match_documentation(client):
    schema = client.get("/openapi.json").json()

    def send(**body: Any) -> Callable[[], Response]:
        return lambda: order(client, **body)

    def stale() -> Response:
        market = app.dependency_overrides[get_paper_service]().market_service
        saved = market.client.last_message_at
        market.client.last_message_at = datetime.now(UTC) - timedelta(minutes=5)
        try:
            return order(client)
        finally:
            market.client.last_message_at = saved

    def disabled() -> Response:
        settings = app.dependency_overrides[get_paper_service]().settings
        settings.paper_trading_enabled = False
        try:
            return order(client)
        finally:
            settings.paper_trading_enabled = True

    for path in ("/api/paper/orders/market", "/api/paper/preview"):
        assert_errors_match(
            schema,
            "post",
            path,
            [
                (400, send(amount_eur="20000")),
                (403, disabled),
                (422, send(symbol="XRPEUR")),
                (422, send(quantity="0.000000001", amount_eur=None)),
                (429, over_limit(write_limiter, send())),
                (503, stale),
            ],
        )


def test_account_includes_valued_positions(client):
    order(client)

    body = client.get("/api/paper/account").json()

    assert body["complete"] is True
    [position] = body["positions"]
    assert (position["symbol"], position["market_value"], position["freshness"]) == (
        "BTCEUR",
        "997.00",
        "live",
    )


def test_equity_history(client):
    order(client)
    [point] = client.get("/api/paper/equity").json()["items"]
    assert (point["equity_eur"], point["cash_eur"]) == ("9997.00", "9000.00")

    params = {"from_ms": point["time_ms"] + 1}
    body = client.get("/api/paper/equity", params=params).json()

    assert body == {"virtual": True, "items": []}


@pytest.mark.parametrize("params", [{"from_ms": 2, "to_ms": 1}, {"from_ms": -1}, {"to_ms": "soon"}])
def test_equity_bad_period_is_422(client, params):
    assert client.get("/api/paper/equity", params=params).status_code == 422


def test_reset_deletes_equity_history(client):
    order(client)

    client.post("/api/paper/reset", json={"confirm": True})

    assert client.get("/api/paper/equity").json()["items"] == []


# ---------- Statistics ----------

STATS_START = datetime(2026, 12, 1, tzinfo=UTC)
EMPTY_STATS = {
    "virtual": True,
    "trades": 0,
    "buys": 0,
    "sells": 0,
    "fees_eur": "0.00",
    "realized_pnl_eur": "0.00",
    "win_rate_percent": None,
    "best_sell": None,
    "worst_sell": None,
    "most_traded": None,
}


async def add_trades(
    session_factory: async_sessionmaker[AsyncSession], *rows: tuple[str, str, str, str | None]
) -> None:
    """(symbol, side, fee, realized_pnl) rows, executed a minute apart from STATS_START."""
    async with session_factory() as session, session.begin():
        for minute, (symbol, side, fee, pnl) in enumerate(rows):
            session.add(
                Trade(
                    account_id=1,
                    symbol=symbol,
                    side=side,
                    order_type="market",
                    quantity=Decimal("0.01"),
                    price=Decimal("50000"),
                    price_source="ask" if side == "buy" else "bid",
                    notional=Decimal("500.00"),
                    fee=Decimal(fee),
                    cash_change=Decimal("0"),
                    realized_pnl=None if pnl is None else Decimal(pnl),
                    cash_after=Decimal("10000.00"),
                    executed_at=STATS_START + timedelta(minutes=minute),
                )
            )


def minute_ms(minute: int) -> int:
    return datetime_to_ms(STATS_START + timedelta(minutes=minute))


def test_stats_of_an_empty_account(client):
    assert client.get("/api/paper/stats").json() == EMPTY_STATS


async def test_stats_with_mixed_gains_and_losses(client, session_factory):
    await add_trades(
        session_factory,
        ("BTCEUR", "buy", "1.00", None),
        ("ETHEUR", "buy", "0.30", None),
        ("BTCEUR", "sell", "0.50", "12.40"),
        ("ETHEUR", "sell", "0.25", "-3.10"),
        ("BTCEUR", "sell", "0.10", "0.00"),  # breaking even is not a successful sell
        ("BTCEUR", "sell", "0.07", "0.01"),
        ("ETHEUR", "sell", "0.20", "-20.05"),
        ("ETHEUR", "sell", "0.10", "5.55"),
        ("BTCEUR", "sell", "0.10", "1.00"),
    )

    body = client.get("/api/paper/stats").json()

    # 0.1 + 0.2 summed as floats would not give exactly 0.30; the fees are summed in cents.
    assert (body["trades"], body["buys"], body["sells"]) == (9, 2, 7)
    assert body["fees_eur"] == "2.62"
    assert body["realized_pnl_eur"] == "-4.19"
    assert body["win_rate_percent"] == "57.1"  # 4 of 7
    assert body["best_sell"]["symbol"] == "BTCEUR"
    assert body["best_sell"]["realized_pnl"] == "12.40"
    assert body["best_sell"]["executed_at"].startswith("2026-12-01T00:02:00")
    assert body["worst_sell"]["symbol"] == "ETHEUR"
    assert body["worst_sell"]["realized_pnl"] == "-20.05"
    assert body["most_traded"] == {"symbol": "BTCEUR", "trades": 5}


def test_stats_with_only_buys(client):
    order(client)

    body = client.get("/api/paper/stats").json()

    assert (body["trades"], body["buys"], body["sells"]) == (1, 1, 0)
    assert body["fees_eur"] == "1.00"
    assert body["realized_pnl_eur"] == "0.00"
    assert body["win_rate_percent"] is None
    assert body["best_sell"] is None
    assert body["worst_sell"] is None
    assert body["most_traded"] == {"symbol": "BTCEUR", "trades": 1}


async def test_stats_of_a_period(client, session_factory):
    await add_trades(
        session_factory,
        ("BTCEUR", "sell", "0.10", "1.00"),
        ("ETHEUR", "sell", "0.20", "-2.00"),
        ("BTCEUR", "sell", "0.30", "3.00"),
    )

    # Both ends are inclusive.
    middle = {"from_ms": minute_ms(1), "to_ms": minute_ms(1)}
    body = client.get("/api/paper/stats", params=middle).json()
    assert (body["trades"], body["fees_eur"], body["realized_pnl_eur"]) == (1, "0.20", "-2.00")
    assert body["win_rate_percent"] == "0.0"
    assert body["best_sell"]["symbol"] == body["worst_sell"]["symbol"] == "ETHEUR"

    body = client.get("/api/paper/stats", params={"from_ms": minute_ms(1)}).json()
    assert (body["trades"], body["realized_pnl_eur"], body["win_rate_percent"]) == (
        2,
        "1.00",
        "50.0",
    )

    after = {"from_ms": minute_ms(3)}
    assert client.get("/api/paper/stats", params=after).json() == EMPTY_STATS


@pytest.mark.parametrize("params", [{"from_ms": 2, "to_ms": 1}, {"from_ms": -1}, {"to_ms": "soon"}])
def test_stats_bad_period_is_422(client, params):
    assert client.get("/api/paper/stats", params=params).status_code == 422


def test_reset_clears_stats(client):
    order(client)
    order(client, side="sell", amount_eur=None, all=True)
    assert client.get("/api/paper/stats").json()["sells"] == 1

    client.post("/api/paper/reset", json={"confirm": True})

    assert client.get("/api/paper/stats").json() == EMPTY_STATS


# ---------- Limit orders ----------

LIMIT_BUY = {**BUY, "limit_price": "48000"}


def place_limit(client: TestClient, **body: Any) -> Response:
    return client.post("/api/paper/limit-orders", json={**LIMIT_BUY, **body})


def test_limit_buy_returns_201_with_order_and_account(client):
    response = place_limit(client)

    assert response.status_code == 201
    body = response.json()
    assert body["virtual"] is True
    order = body["order"]
    assert (order["virtual"], order["status"], order["side"]) == (True, "open", "buy")
    # No stepSize loaded here, so the 8-decimal step spends the whole amount.
    assert (order["limit_price"], order["reserved_eur"]) == ("48000", "1000.00")
    assert (body["account"]["reserved_cash"], body["account"]["available_cash"]) == (
        "1000.00",
        "9000.00",
    )


def test_limit_orders_list_open_newest_first(client):
    first = place_limit(client, amount_eur="100").json()["order"]["id"]
    second = place_limit(client, amount_eur="200").json()["order"]["id"]
    client.delete(f"/api/paper/limit-orders/{first}")

    open_orders = client.get("/api/paper/limit-orders").json()
    every_order = client.get("/api/paper/limit-orders", params={"status": "all"}).json()

    assert open_orders["virtual"] is True
    assert [item["id"] for item in open_orders["items"]] == [second]
    assert [item["id"] for item in every_order["items"]] == [second, first]


@pytest.mark.parametrize("params", [{"status": "done"}, {"limit": 0}, {"limit": 201}])
def test_limit_orders_bad_query_is_422(client, params):
    assert client.get("/api/paper/limit-orders", params=params).status_code == 422


def test_limit_orders_unknown_symbol_is_404(client):
    response = client.get("/api/paper/limit-orders", params={"symbol": "XRPEUR"})

    assert response.status_code == 404


def test_cancel_limit_order(client):
    order_id = place_limit(client).json()["order"]["id"]

    response = client.delete(f"/api/paper/limit-orders/{order_id}")

    assert response.status_code == 200
    assert response.json()["order"]["status"] == "cancelled"
    assert response.json()["account"]["reserved_cash"] == "0.00"
    again = client.delete(f"/api/paper/limit-orders/{order_id}")
    assert (again.status_code, again.json()) == (409, {"detail": "Limit nalog više nije otvoren"})
    assert client.delete("/api/paper/limit-orders/999").status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"limit_price": None},
        {"limit_price": "0"},
        {"limit_price": "-1"},
        {"limit_price": "48000.000000001"},
        {"limit_price": "NaN"},
        {"limit_price": "50000"},  # the ask is already there
        {"symbol": "XRPEUR"},
        {"amount_eur": None},
    ],
)
def test_invalid_limit_order_is_422(client, body):
    assert place_limit(client, **body).status_code == 422


def test_reset_cancels_open_limit_orders(client):
    place_limit(client)

    client.post("/api/paper/reset", json={"confirm": True})

    assert client.get("/api/paper/limit-orders").json()["items"] == []
    cancelled = client.get("/api/paper/limit-orders", params={"status": "cancelled"}).json()
    assert len(cancelled["items"]) == 1


@pytest.mark.parametrize("settings", [Settings(_env_file=None, paper_trading_enabled=False)])
def test_switched_off_server_rejects_limit_orders(client, settings):
    assert place_limit(client).status_code == 403
    assert client.delete("/api/paper/limit-orders/1").status_code == 403
    assert client.get("/api/paper/limit-orders").status_code == 200


def test_limit_order_errors_match_documentation(client):
    schema = client.get("/openapi.json").json()
    paper = app.dependency_overrides[get_paper_service]()

    def send(**body: Any) -> Callable[[], Response]:
        return lambda: place_limit(client, **body)

    def stale() -> Response:
        saved = paper.market_service.client.last_message_at
        paper.market_service.client.last_message_at = datetime.now(UTC) - timedelta(minutes=5)
        try:
            return place_limit(client)
        finally:
            paper.market_service.client.last_message_at = saved

    def disabled(send_request: Callable[[], Response]) -> Callable[[], Response]:
        def run() -> Response:
            paper.settings.paper_trading_enabled = False
            try:
                return send_request()
            finally:
                paper.settings.paper_trading_enabled = True

        return run

    assert_errors_match(
        schema,
        "post",
        "/api/paper/limit-orders",
        [
            (400, send(amount_eur="20000")),
            (403, disabled(send())),
            (422, send(limit_price="50000")),
            (429, over_limit(write_limiter, send(amount_eur="20"))),
            (503, stale),
        ],
    )

    order_id = place_limit(client).json()["order"]["id"]

    def cancel(path_id: Any) -> Callable[[], Response]:
        return lambda: client.delete(f"/api/paper/limit-orders/{path_id}")

    assert_errors_match(
        schema,
        "delete",
        "/api/paper/limit-orders/{order_id}",
        [
            (403, disabled(cancel(order_id))),
            (404, cancel(999)),
            (409, lambda: (cancel(order_id)(), cancel(order_id)())[1]),
            (422, cancel("x")),
            (429, over_limit(write_limiter, cancel(999))),
        ],
    )


# ---------- Stop-loss and take-profit ----------


def put_exits(client: TestClient, symbol: str = "BTCEUR", **body: Any) -> Response:
    return client.put(f"/api/paper/positions/{symbol}/exits", json=body)


def test_set_and_remove_exit_levels(client):
    order(client)

    response = put_exits(client, stop_loss="45000", take_profit=55000)

    assert response.status_code == 200
    body = response.json()
    assert (body["virtual"], body["symbol"]) == (True, "BTCEUR")
    assert (body["stop_loss_price"], body["take_profit_price"]) == ("45000", "55000")
    [position] = client.get("/api/paper/positions").json()["items"]
    assert (position["stop_loss_price"], position["take_profit_price"]) == ("45000", "55000")

    # null and a missing key both remove a level; the symbol is normalized like elsewhere.
    body = put_exits(client, "btc-eur", stop_loss=None).json()
    assert (body["stop_loss_price"], body["take_profit_price"]) == (None, None)


@pytest.mark.parametrize(
    "body",
    [
        {"stop_loss": "0"},
        {"stop_loss": "-1"},
        {"take_profit": "0"},
        {"take_profit": "NaN"},
        {"stop_loss": "1000000001"},
        {"stop_loss": "abc"},
    ],
)
def test_invalid_exit_level_is_422(client, body):
    order(client)

    assert put_exits(client, **body).status_code == 422


def test_exit_level_on_the_wrong_side_of_the_bid_is_422_with_a_message(client):
    order(client)

    stop_loss = put_exits(client, stop_loss="50000")
    take_profit = put_exits(client, take_profit="49000")

    assert (stop_loss.status_code, stop_loss.json()["detail"]) == (
        422,
        "Stop-loss mora biti ispod trenutne cene (49900)",
    )
    assert (take_profit.status_code, take_profit.json()["detail"]) == (
        422,
        "Take-profit mora biti iznad trenutne cene (49900)",
    )


def test_exit_levels_without_a_position_or_pair_are_404(client):
    assert put_exits(client, stop_loss="45000").status_code == 404
    assert put_exits(client, "XRPEUR", stop_loss="45000").status_code == 404


def test_exit_levels_errors_match_documentation(client):
    schema = client.get("/openapi.json").json()
    paper = app.dependency_overrides[get_paper_service]()
    order(client)

    def send(symbol: str = "BTCEUR", **body: Any) -> Callable[[], Response]:
        return lambda: put_exits(client, symbol, **body)

    def stale() -> Response:
        saved = paper.market_service.client.last_message_at
        paper.market_service.client.last_message_at = datetime.now(UTC) - timedelta(minutes=5)
        try:
            return put_exits(client, stop_loss="45000")
        finally:
            paper.market_service.client.last_message_at = saved

    def disabled() -> Response:
        paper.settings.paper_trading_enabled = False
        try:
            return put_exits(client, stop_loss="45000")
        finally:
            paper.settings.paper_trading_enabled = True

    assert_errors_match(
        schema,
        "put",
        "/api/paper/positions/{symbol}/exits",
        [
            (403, disabled),
            (404, send("ETHEUR", stop_loss="45000")),
            (422, send(stop_loss="50000")),
            (429, over_limit(write_limiter, send(stop_loss="45000"))),
            (503, stale),
        ],
    )


def test_reset_removes_exit_levels(client):
    order(client)
    put_exits(client, stop_loss="45000", take_profit="55000")

    client.post("/api/paper/reset", json={"confirm": True})
    order(client)

    [position] = client.get("/api/paper/positions").json()["items"]
    assert (position["stop_loss_price"], position["take_profit_price"]) == (None, None)


@pytest.mark.parametrize("settings", [Settings(_env_file=None, paper_trading_enabled=False)])
def test_switched_off_server_rejects_exit_levels(client, settings):
    assert put_exits(client, stop_loss="45000").status_code == 403


# ---------- Trade reasons ----------


def patch_reason(client: TestClient, trade_id: int, reason: Any) -> Response:
    return client.patch(f"/api/paper/trades/{trade_id}", json={"reason": reason})


def test_order_with_reason_stores_it_trimmed(client):
    response = order(client, reason="  Buying the dip after the news  ")

    assert response.status_code == 201
    assert response.json()["trade"]["reason"] == "Buying the dip after the news"
    [trade] = client.get("/api/paper/trades").json()["items"]
    assert trade["reason"] == "Buying the dip after the news"


@pytest.mark.parametrize("body", [{}, {"reason": None}, {"reason": ""}, {"reason": "   "}])
def test_order_without_reason_has_null(client, body):
    response = order(client, **body)

    assert response.status_code == 201
    assert response.json()["trade"]["reason"] is None


def test_reason_of_200_characters_is_accepted_but_201_is_422(client):
    assert order(client, reason="x" * 200).status_code == 201
    # Counted after trimming, so the spaces do not count.
    assert order(client, reason=f"  {'x' * 200}  ").status_code == 201

    assert order(client, reason="x" * 201).status_code == 422
    assert place_limit(client, reason="x" * 201).status_code == 422
    [trade, *_] = client.get("/api/paper/trades").json()["items"]
    assert patch_reason(client, trade["id"], "x" * 201).status_code == 422


def stored_trade(client: TestClient) -> dict[str, Any]:
    # Read back from the database, like the PATCH response, so executed_at has the same form.
    return client.get("/api/paper/trades").json()["items"][0]


def test_changing_the_reason_changes_nothing_else(client):
    order(client, reason="first")
    before = stored_trade(client)
    account_before = client.get("/api/paper/account").json()

    response = patch_reason(client, before["id"], "  second thoughts  ")

    assert response.status_code == 200
    after = response.json()
    assert after == {**before, "reason": "second thoughts"}
    assert client.get("/api/paper/trades").json()["items"] == [after]
    assert client.get("/api/paper/account").json() == account_before


def test_changing_the_reason_ignores_other_fields(client):
    order(client)
    before = stored_trade(client)

    response = client.patch(
        f"/api/paper/trades/{before['id']}",
        json={"reason": "why", "price": "1", "quantity": "1000", "cash_change": "1000000"},
    )

    assert response.status_code == 200
    assert response.json() == {**before, "reason": "why"}


def test_empty_reason_removes_it(client):
    trade_id = order(client, reason="first").json()["trade"]["id"]

    assert patch_reason(client, trade_id, "  ").json()["reason"] is None
    assert patch_reason(client, trade_id, None).json()["reason"] is None


def test_reason_of_an_unknown_trade_is_404(client):
    response = patch_reason(client, 999, "why")

    assert response.status_code == 404
    assert response.json()["detail"] == "Trgovanje ne postoji"


@pytest.mark.parametrize("body", [{}, {"reason": 5}, {"reason": ["x"]}])
def test_invalid_reason_body_is_422(client, body):
    trade_id = order(client).json()["trade"]["id"]

    assert client.patch(f"/api/paper/trades/{trade_id}", json=body).status_code == 422


async def test_limit_order_passes_its_reason_to_the_trade(client):
    placed = place_limit(client, reason="  Waiting for 48k  ")
    assert placed.json()["order"]["reason"] == "Waiting for 48k"
    paper = app.dependency_overrides[get_paper_service]()
    [stored] = paper.open_limit_orders("BTCEUR")

    fill = await paper.fill_limit_order(stored)

    assert fill is not None
    assert fill.trade.reason == "Waiting for 48k"
    assert client.get("/api/paper/trades").json()["items"][0]["reason"] == "Waiting for 48k"


@pytest.mark.parametrize(
    ("kind", "levels", "reason"),
    [
        ("stop_loss", {"stop_loss": "45000"}, "Stop-loss"),
        ("take_profit", {"take_profit": "55000"}, "Take-profit"),
    ],
)
async def test_exit_level_sell_gets_its_reason(client, kind, levels, reason):
    order(client, reason="Buying the dip")
    put_exits(client, **levels)
    paper = app.dependency_overrides[get_paper_service]()

    result = await paper.trigger_exit("BTCEUR", kind)

    assert result is not None
    assert result.trade.reason == reason
    sell, buy = client.get("/api/paper/trades").json()["items"]
    assert (sell["reason"], buy["reason"]) == (reason, "Buying the dip")


def test_trade_reason_errors_match_documentation(client):
    schema = client.get("/openapi.json").json()
    paper = app.dependency_overrides[get_paper_service]()
    trade_id = order(client).json()["trade"]["id"]

    def send(target: int = trade_id, reason: Any = "why") -> Callable[[], Response]:
        return lambda: patch_reason(client, target, reason)

    def disabled() -> Response:
        paper.settings.paper_trading_enabled = False
        try:
            return patch_reason(client, trade_id, "why")
        finally:
            paper.settings.paper_trading_enabled = True

    assert_errors_match(
        schema,
        "patch",
        "/api/paper/trades/{trade_id}",
        [
            (403, disabled),
            (404, send(999)),
            (422, send(reason="x" * 201)),
            (429, over_limit(write_limiter, send())),
        ],
    )


@pytest.mark.parametrize("settings", [Settings(_env_file=None, paper_trading_enabled=False)])
def test_switched_off_server_rejects_reason_changes(client, settings):
    assert patch_reason(client, 1, "why").status_code == 403
