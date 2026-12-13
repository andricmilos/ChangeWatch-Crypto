import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.database import Base
from app.models import Position, Trade, VirtualAccount
from app.schemas.market import MarketTicker
from app.services import paper_trading_service
from app.services.exchange_client import SymbolPrecision, to_display_symbol
from app.services.market_data_service import MarketDataService
from app.services.paper_math import OrderRejected
from app.services.paper_trading_service import OrderRequest, PaperTradingService
from app.services.precision_service import PrecisionService

D = Decimal


class RecordingManager:
    """Stands in for ConnectionManager and remembers every message sent to browsers."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def broadcast(self, message: dict[str, Any]) -> None:
        self.messages.append(message)


class Market:
    """Feeds tickers into a never-started MarketDataService, with increasing event times."""

    def __init__(self, service: MarketDataService) -> None:
        self.service = service
        self.ticks = 0

    async def quote(
        self,
        symbol: str = "BTCEUR",
        *,
        bid: str | None = None,
        ask: str | None = None,
        last: str | None = None,
    ) -> None:
        self.ticks += 1
        ticker = MarketTicker(
            symbol=symbol,
            display_symbol=to_display_symbol(symbol),
            last_price=D(last or bid or ask or "0"),
            bid_price=None if bid is None else D(bid),
            ask_price=None if ask is None else D(ask),
            event_time=datetime.now(UTC) + timedelta(seconds=self.ticks),
        )
        await self.service.handle_ticker(ticker)

    def go_stale(self) -> None:
        self.service.client.last_message_at = datetime.now(UTC) - timedelta(minutes=5)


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
async def market_service(settings) -> AsyncIterator[MarketDataService]:
    # Never started, so there is no Binance connection; tickers are fed in directly.
    service = MarketDataService(settings)
    service.client.status = "connected"
    service.client.last_message_at = datetime.now(UTC)
    yield service
    await service.stop()


@pytest.fixture
async def market(market_service) -> Market:
    market = Market(market_service)
    await market.quote(bid="49900", ask="50000")
    return market


@pytest.fixture
async def precision(settings) -> PrecisionService:
    async def fetch() -> dict[str, SymbolPrecision]:
        return {"BTCEUR": SymbolPrecision(2, 5, step_size=D("0.00001"))}

    service = PrecisionService(fetch, settings.supported_symbols)
    await service.run()
    return service


@pytest.fixture
def manager() -> RecordingManager:
    return RecordingManager()


@pytest.fixture
async def paper(session_factory, market_service, settings, precision, manager):
    service = PaperTradingService(session_factory, market_service, settings, precision, manager)
    await service.ensure_account()
    return service


async def stored(session_factory) -> tuple[VirtualAccount, list[Position], int]:
    async with session_factory() as session:
        account = await session.get(VirtualAccount, 1)
        positions = list(await session.scalars(select(Position)))
        trades = await session.scalar(select(func.count()).select_from(Trade))
    assert account is not None
    return account, positions, trades or 0


async def rejected(action) -> OrderRejected:
    with pytest.raises(OrderRejected) as exc:
        await action
    return exc.value


# ---------- Buying ----------


async def test_buy_for_eur_amount_at_ask_with_fee_and_rounding(paper, market, session_factory):
    result = await paper.buy("BTCEUR", amount_eur=D("1000"))

    trade = result.trade
    # 1000 / (50000 × 1.001) = 0.0199800..., rounded down to the 0.00001 step.
    assert (trade.quantity, trade.price, trade.price_source) == (D("0.01998"), D("50000"), "ask")
    # Fee 0.999 rounds half up to 1.00.
    assert (trade.notional, trade.fee, trade.cash_change) == (D("999.00"), D("1.00"), D("-1000"))
    assert trade.realized_pnl is None
    assert trade.cash_after == D("9000.00")
    assert trade.virtual is True

    account, [position], trades = await stored(session_factory)
    assert account.cash_balance == D("9000.00")
    assert (position.quantity, position.cost_basis) == (D("0.01998"), D("1000.00"))
    assert trades == 1


async def test_buy_by_quantity_puts_the_fee_on_top(paper, market, session_factory):
    result = await paper.buy("BTCEUR", quantity=D("0.010009"))

    trade = result.trade
    assert (trade.quantity, trade.notional, trade.fee) == (D("0.01000"), D("500.00"), D("0.50"))
    assert result.account.cash_balance == D("9499.50")


async def test_without_bid_and_ask_both_sides_use_last(paper, market):
    await market.quote(last="40000")

    buy = await paper.buy("BTCEUR", quantity=D("0.01"))
    sell = await paper.sell("BTCEUR", all=True)

    assert (buy.trade.price, buy.trade.price_source) == (D("40000"), "last")
    assert (sell.trade.price, sell.trade.price_source) == (D("40000"), "last")


async def test_average_price_after_two_buys_at_different_prices(paper, market):
    await paper.buy("BTCEUR", quantity=D("0.01"))  # 500.00 + 0.50 fee
    await market.quote(bid="59900", ask="60000")
    await paper.buy("BTCEUR", quantity=D("0.01"))  # 600.00 + 0.60 fee

    [position] = await paper.positions()
    assert (position.quantity, position.cost_basis) == (D("0.02000"), D("1101.10"))
    assert position.avg_price == D("55055.00000000")


# ---------- Selling ----------


async def test_sell_all_at_bid_realizes_a_loss_and_deletes_the_position(
    paper, market, session_factory
):
    await paper.buy("BTCEUR", amount_eur=D("1000"))

    result = await paper.sell("BTCEUR", all=True)

    trade = result.trade
    assert (trade.quantity, trade.price, trade.price_source) == (D("0.01998"), D("49900"), "bid")
    # 0.01998 × 49900 = 997.002 -> 997.00; fee 1.00; cost 1000.00.
    assert (trade.notional, trade.fee, trade.cash_change) == (D("997.00"), D("1.00"), D("996.00"))
    assert trade.realized_pnl == D("-4.00")
    assert result.account.realized_pnl == D("-4.00")

    account, positions, _ = await stored(session_factory)
    assert account.cash_balance == D("9996.00")
    assert positions == []


async def test_partial_sell_realizes_a_profit_and_keeps_the_average_price(paper, market):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    await market.quote(bid="60000", ask="60010")

    result = await paper.sell("BTCEUR", quantity=D("0.01"))

    # Proceeds 600.00 - 0.60; cost of the sold part 1000 × 0.01 / 0.01998 = 500.50.
    assert result.trade.realized_pnl == D("98.90")
    [position] = await paper.positions()
    assert (position.quantity, position.cost_basis) == (D("0.00998"), D("499.50"))


async def test_account_values_positions_at_the_bid(paper, market):
    await paper.buy("BTCEUR", amount_eur=D("1000"))

    account = await paper.account()

    # 0.01998 × 49900 = 997.00
    assert account.positions_value == D("997.00")
    assert account.equity == D("9997.00")
    assert account.unrealized_pnl == D("-3.00")
    assert (account.total_pnl, account.total_pnl_percent) == (D("-3.00"), D("-0.03"))
    assert account.freshness == "live"


async def test_pair_without_any_price_gives_null_values_not_zero(
    paper, market, session_factory, settings
):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    # The same account seen by a server that has not received a single ticker yet.
    fresh_market = MarketDataService(settings)
    restarted = PaperTradingService(session_factory, fresh_market, settings)

    account = await restarted.account()
    [position] = await restarted.positions()

    assert (position.price, position.market_value, position.unrealized_pnl) == (None, None, None)
    assert (account.positions_value, account.equity, account.total_pnl) == (None, None, None)
    assert account.freshness == "no_data"


# ---------- Refused orders ----------


async def test_not_enough_cash(paper, market, session_factory):
    error = await rejected(paper.buy("BTCEUR", amount_eur=D("20000")))

    assert (error.status_code, error.detail) == (400, "Nedovoljno sredstava")
    assert (await stored(session_factory))[2] == 0


async def test_not_enough_quantity(paper, market):
    await paper.buy("BTCEUR", quantity=D("0.01"))

    error = await rejected(paper.sell("BTCEUR", quantity=D("1")))

    assert (error.status_code, error.detail) == (400, "Nedovoljna količina")


async def test_selling_without_a_position(paper, market):
    error = await rejected(paper.sell("BTCEUR", all=True))

    assert error.status_code == 400
    assert "nema pozicije za BTCEUR" in error.detail


async def test_below_minimum(paper, market):
    error = await rejected(paper.buy("BTCEUR", amount_eur=D("5")))

    assert (error.status_code, error.detail) == (400, "Najmanji nalog je 10,00 EUR")


async def test_stale_data_is_refused(paper, market, session_factory):
    market.go_stale()

    error = await rejected(paper.buy("BTCEUR", amount_eur=D("100")))

    assert error.status_code == 503
    assert error.detail == "Podaci za BTCEUR nisu sveži – nalog nije izvršen"
    assert (await stored(session_factory))[2] == 0


async def test_pair_without_data_is_refused(paper, market):
    error = await rejected(paper.buy("ETHEUR", amount_eur=D("100")))

    assert error.status_code == 503


async def test_unknown_pair_is_refused(paper, market):
    error = await rejected(paper.buy("XRPEUR", amount_eur=D("100")))

    assert (error.status_code, error.detail) == (422, "Nepodržan par: XRPEUR")


@pytest.mark.parametrize("settings", [Settings(_env_file=None, paper_trading_enabled=False)])
async def test_switched_off(paper, market, settings):
    buy = await rejected(paper.buy("BTCEUR", amount_eur=D("100")))
    reset = await rejected(paper.reset())

    assert buy.status_code == reset.status_code == 403
    assert (await paper.account()).cash_balance == D("10000")


async def test_refused_order_sends_nothing(paper, market, manager):
    await rejected(paper.buy("BTCEUR", amount_eur=D("20000")))

    assert manager.messages == []


# ---------- Concurrency and atomicity ----------


async def test_two_simultaneous_orders_cannot_spend_more_than_the_balance(
    paper, market, session_factory
):
    results = await asyncio.gather(
        paper.buy("BTCEUR", amount_eur=D("6000")),
        paper.buy("BTCEUR", amount_eur=D("6000")),
        return_exceptions=True,
    )

    executed = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, OrderRejected)]
    assert len(executed) == len(refused) == 1
    assert refused[0].detail == "Nedovoljno sredstava"
    account, _, trades = await stored(session_factory)
    assert account.cash_balance == D("10000") + executed[0].trade.cash_change
    assert account.cash_balance >= D("4000")
    assert trades == 1


async def test_two_simultaneous_sell_all_sell_once(paper, market, session_factory):
    await paper.buy("BTCEUR", amount_eur=D("1000"))

    results = await asyncio.gather(
        paper.sell("BTCEUR", all=True), paper.sell("BTCEUR", all=True), return_exceptions=True
    )

    assert sum(isinstance(r, OrderRejected) for r in results) == 1
    account, positions, trades = await stored(session_factory)
    assert (account.cash_balance, positions, trades) == (D("9996.00"), [], 2)


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_failure_mid_order_changes_nothing(
    paper, market, session_factory, manager, monkeypatch, side
):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    before_account, [before_position], before_trades = await stored(session_factory)
    manager.messages.clear()

    def broken_trade(**kwargs):
        # Cash and position are already changed in the session when the trade row fails.
        raise RuntimeError("disk full")

    monkeypatch.setattr(paper_trading_service, "Trade", broken_trade)
    request = OrderRequest("BTCEUR", side, amount_eur=D("100")) if side == "buy" else None
    with pytest.raises(RuntimeError):
        if request is not None:
            await paper.execute(request)
        else:
            await paper.sell("BTCEUR", quantity=D("0.005"))

    account, [position], trades = await stored(session_factory)
    assert account.cash_balance == before_account.cash_balance
    assert (position.quantity, position.cost_basis) == (
        before_position.quantity,
        before_position.cost_basis,
    )
    assert trades == before_trades
    assert manager.messages == []
    # The lock was released: the next order still works.
    monkeypatch.undo()
    await paper.buy("BTCEUR", amount_eur=D("100"))


# ---------- Preview, history and reset ----------


async def test_preview_changes_nothing(paper, market, session_factory, manager):
    preview = await paper.preview(OrderRequest("BTCEUR", "buy", amount_eur=D("1000")))

    assert (preview.quantity, preview.price, preview.price_source) == (
        D("0.01998"),
        D("50000"),
        "ask",
    )
    assert (preview.fee, preview.cash_change, preview.cash_after) == (
        D("1.00"),
        D("-1000.00"),
        D("9000.00"),
    )
    account, positions, trades = await stored(session_factory)
    assert (account.cash_balance, positions, trades) == (D("10000"), [], 0)
    assert manager.messages == []


async def test_preview_runs_the_same_checks(paper, market):
    error = await rejected(paper.preview(OrderRequest("BTCEUR", "buy", amount_eur=D("20000"))))

    assert error.status_code == 400


async def test_trades_newest_first_with_paging(paper, market):
    for _ in range(3):
        await paper.buy("BTCEUR", amount_eur=D("100"))

    newest_first = [trade.id for trade in await paper.trades()]
    assert newest_first == sorted(newest_first, reverse=True)
    assert [t.id for t in await paper.trades(limit=2)] == newest_first[:2]
    assert [t.id for t in await paper.trades(before_id=newest_first[1])] == newest_first[2:]
    assert await paper.trades(symbol="ETHEUR") == []


async def test_reset_restores_cash_and_deletes_positions_and_history(
    paper, market, session_factory, manager
):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    manager.messages.clear()

    view = await paper.reset()

    assert (view.cash_balance, view.equity, view.realized_pnl) == (
        D("10000"),
        D("10000.00"),
        D("0.00"),
    )
    assert view.reset_at is not None
    account, positions, trades = await stored(session_factory)
    assert (account.reset_count, positions, trades) == (1, [], 0)
    assert [m["type"] for m in manager.messages] == ["paper_reset"]


async def test_order_broadcasts_trade_then_account(paper, market, manager):
    await paper.buy("BTCEUR", amount_eur=D("1000"))

    assert [m["type"] for m in manager.messages] == ["paper_trade", "paper_account"]
    assert all(m["data"]["virtual"] is True for m in manager.messages)
    assert manager.messages[0]["data"]["quantity"] == "0.01998"


async def test_ensure_account_creates_it_once(session_factory, market_service, settings):
    service = PaperTradingService(session_factory, market_service, settings)

    await service.ensure_account()
    await service.ensure_account()

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(VirtualAccount)) == 1
