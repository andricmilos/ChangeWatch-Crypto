import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.database import Base
from app.models import EquitySnapshot, LimitOrder, Position, Trade, VirtualAccount
from app.schemas.market import MarketTicker
from app.services import paper_trading_service
from app.services.background import BackgroundTasks
from app.services.exchange_client import SymbolPrecision, spread_percent, to_display_symbol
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
            # As parse_ticker does it: a spread only with both sides of the book.
            spread_percent=None if bid is None or ask is None else spread_percent(D(bid), D(ask)),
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
    assert account.complete is False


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
    if side == "buy":
        order = paper.execute(OrderRequest("BTCEUR", side, amount_eur=D("100")))
    else:
        order = paper.sell("BTCEUR", quantity=D("0.005"))
    with pytest.raises(RuntimeError):
        await order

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


@pytest.mark.parametrize(
    ("bid", "ask", "spread", "high"),
    [
        ("49900", "50000", D("0.200"), False),
        # Exactly at SPREAD_WARNING_PERCENT (0.5) is not above it, as in /api/markets.
        ("9975", "10025", D("0.500"), False),
        ("9900", "10000", D("1.005"), True),
    ],
)
async def test_preview_reports_the_spread_against_the_warning_threshold(
    paper, market, settings, bid, ask, spread, high
):
    await market.quote(bid=bid, ask=ask)

    preview = await paper.preview(OrderRequest("BTCEUR", "buy", amount_eur=D("1000")))

    assert settings.spread_warning_percent == D("0.5")
    assert (preview.spread_percent, preview.high_spread) == (spread, high)


async def test_preview_without_bid_and_ask_has_no_spread(paper, market):
    await market.quote(last="50000")

    preview = await paper.preview(OrderRequest("BTCEUR", "buy", amount_eur=D("1000")))

    assert (preview.spread_percent, preview.high_spread) == (None, None)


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
    assert [m["type"] for m in manager.messages] == ["paper_reset", "paper_account_updated"]


async def test_order_broadcasts_trade_then_account(paper, market, manager):
    await paper.buy("BTCEUR", amount_eur=D("1000"))

    assert [m["type"] for m in manager.messages] == ["paper_trade", "paper_account_updated"]
    assert all(m["data"]["virtual"] is True for m in manager.messages)
    assert manager.messages[0]["data"]["quantity"] == "0.01998"


async def test_ensure_account_creates_it_once(session_factory, market_service, settings):
    service = PaperTradingService(session_factory, market_service, settings)

    await service.ensure_account()
    await service.ensure_account()

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(VirtualAccount)) == 1


# ---------- Valuation ----------


async def test_valuation_with_several_positions(paper, market):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    await market.quote("ETHEUR", bid="2990", ask="3000")
    await paper.buy("ETHEUR", amount_eur=D("500"))
    await market.quote(bid="51000", ask="51100")
    await market.quote("ETHEUR", bid="2900", ask="2910")

    account = await paper.account()

    btc, eth = account.positions
    # 0.01998 × 51000 = 1018.98 against 1000.00 paid
    assert (btc.price, btc.market_value) == (D("51000"), D("1018.98"))
    assert (btc.unrealized_pnl, btc.unrealized_pnl_percent) == (D("18.98"), D("1.90"))
    # ETHEUR has no step loaded: 500 / 3003 = 0.16650016 (8 decimals); × 2900 = 482.85
    assert (eth.quantity, eth.market_value) == (D("0.16650016"), D("482.85"))
    assert (eth.unrealized_pnl, eth.unrealized_pnl_percent) == (D("-17.15"), D("-3.43"))
    assert account.cash_balance == D("8500.00")
    assert (account.positions_value, account.equity) == (D("1501.83"), D("10001.83"))
    assert (account.total_pnl, account.total_pnl_percent) == (D("1.83"), D("0.02"))
    assert account.unrealized_pnl == D("1.83")
    assert (account.freshness, account.complete) == ("live", True)


async def test_stale_position_is_valued_at_the_last_known_price(paper, market):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    market.go_stale()

    account = await paper.account()

    [position] = account.positions
    assert (position.freshness, position.price, position.market_value) == (
        "stale",
        D("49900"),
        D("997.00"),
    )
    assert (account.equity, account.freshness, account.complete) == (
        D("9997.00"),
        "stale",
        True,
    )


async def test_pair_without_price_makes_the_totals_incomplete(
    paper, market, session_factory, settings
):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    await market.quote("ETHEUR", bid="2990", ask="3000")
    await paper.buy("ETHEUR", amount_eur=D("500"))
    # After a restart only BTCEUR has sent a price so far.
    fresh_market = MarketDataService(settings)
    fresh_market.client.last_message_at = datetime.now(UTC)
    await Market(fresh_market).quote(bid="49900", ask="50000")
    restarted = PaperTradingService(session_factory, fresh_market, settings)

    account = await restarted.account()

    btc, eth = account.positions
    assert btc.market_value == D("997.00")
    assert (eth.market_value, eth.unrealized_pnl, eth.freshness) == (None, None, "no_data")
    assert (account.positions_value, account.equity, account.total_pnl) == (None, None, None)
    assert account.complete is False
    await fresh_market.stop()


# ---------- Live valuation ----------


class Clock:
    """Replaces the wall clock: UTC milliseconds that only move when a test says so."""

    def __init__(self, ms: int = 1_765_620_000_000) -> None:
        self.ms = ms

    def __call__(self) -> int:
        return self.ms


class ManualSleep:
    """Replaces asyncio.sleep in the background loops: each wait ends only on release()."""

    def __init__(self) -> None:
        self.calls: list[float] = []
        self._released = asyncio.Semaphore(0)

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        await self._released.acquire()

    def release(self) -> None:
        self._released.release()


async def eventually(condition) -> None:
    # Like wait_until in test_exchange_client, but with real pauses: the loops read the
    # database through aiosqlite's thread, so yielding to the event loop is not enough.
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was never met")


async def settle() -> None:
    """Gives the background loops time to do anything they still would."""
    await asyncio.sleep(0.05)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def sleeper() -> ManualSleep:
    return ManualSleep()


@pytest.fixture
async def background() -> AsyncIterator[BackgroundTasks]:
    tasks = BackgroundTasks()
    yield tasks
    await tasks.stop_all()


@pytest.fixture
async def timed_paper(
    session_factory, market_service, settings, precision, manager, clock, sleeper
):
    service = PaperTradingService(
        session_factory, market_service, settings, precision, manager, clock=clock, sleep=sleeper
    )
    await service.ensure_account()
    return service


def ticker_event(market_service: MarketDataService, symbol: str = "BTCEUR") -> dict[str, Any]:
    return {"type": "ticker", "data": market_service.ticker(symbol)}


def valuations(manager: RecordingManager) -> list[dict[str, Any]]:
    return [m for m in manager.messages if m["type"] == "paper_account_updated"]


async def test_price_ticks_refresh_the_valuation_at_most_once_per_second(
    timed_paper, background, market, market_service, manager, sleeper
):
    await timed_paper.buy("BTCEUR", amount_eur=D("1000"))
    manager.messages.clear()
    background.start("paper_valuation", timed_paper.run_valuation_updates())

    await market.quote(bid="51000", ask="51100")
    for _ in range(5):
        await timed_paper.handle_event(ticker_event(market_service))
    await eventually(lambda: sleeper.calls == [1.0])
    # Every tick during the pause is folded into one update after it.
    for _ in range(5):
        await timed_paper.handle_event(ticker_event(market_service))
    await settle()
    assert len(valuations(manager)) == 1

    sleeper.release()
    await eventually(lambda: len(valuations(manager)) == 2)
    await settle()

    assert len(valuations(manager)) == 2
    assert valuations(manager)[0]["data"]["equity"] == "10018.98"
    assert valuations(manager)[0]["data"]["virtual"] is True


async def test_ticks_without_a_held_pair_send_nothing(
    timed_paper, background, market, market_service, manager
):
    background.start("paper_valuation", timed_paper.run_valuation_updates())
    await timed_paper.handle_event(ticker_event(market_service))
    await timed_paper.buy("BTCEUR", amount_eur=D("1000"))
    await market.quote("ETHEUR", bid="2990", ask="3000")
    manager.messages.clear()

    await timed_paper.handle_event(ticker_event(market_service, "ETHEUR"))
    await settle()

    assert manager.messages == []


async def test_no_valuation_after_selling_everything(
    timed_paper, background, market, market_service, manager
):
    await timed_paper.buy("BTCEUR", amount_eur=D("1000"))
    await timed_paper.sell("BTCEUR", all=True)
    background.start("paper_valuation", timed_paper.run_valuation_updates())
    manager.messages.clear()

    await timed_paper.handle_event(ticker_event(market_service))
    await settle()

    assert manager.messages == []


# ---------- Equity snapshots ----------


async def snapshots(session_factory) -> list[tuple[int, Decimal, Decimal]]:
    async with session_factory() as session:
        rows = await session.scalars(select(EquitySnapshot).order_by(EquitySnapshot.time_ms))
        return [(s.time_ms, s.equity_eur, s.cash_eur) for s in rows]


async def test_snapshot_every_five_minutes(
    timed_paper, background, market, session_factory, clock, sleeper
):
    await timed_paper.buy("BTCEUR", amount_eur=D("1000"))
    start = clock.ms
    async with session_factory() as session:
        await session.execute(sql_delete(EquitySnapshot))
        await session.commit()
    timed_paper.start(background)

    await eventually(lambda: sleeper.calls.count(300) == 1)
    clock.ms += 300_000
    await market.quote(bid="51000", ask="51100")
    sleeper.release()
    await eventually(lambda: sleeper.calls.count(300) == 2)

    assert await snapshots(session_factory) == [
        (start, D("9997.00"), D("9000.00")),
        (start + 300_000, D("10018.98"), D("9000.00")),
    ]


async def test_snapshot_right_after_an_order(timed_paper, market, session_factory, clock):
    await timed_paper.buy("BTCEUR", amount_eur=D("1000"))
    clock.ms += 1_000
    await timed_paper.sell("BTCEUR", quantity=D("0.01"))

    assert await snapshots(session_factory) == [
        (clock.ms - 1_000, D("9997.00"), D("9000.00")),
        # 0.01 × 49900 = 499.00 - 0.50 fee; 0.00998 left × 49900 = 498.00
        (clock.ms, D("9996.50"), D("9498.50")),
    ]


async def test_no_snapshot_while_a_pair_has_no_price(paper, session_factory, settings):
    # A position stored earlier, on a server that has no price for it yet.
    async with session_factory() as session, session.begin():
        session.add(
            Position(account_id=1, symbol="BTCEUR", quantity=D("0.01"), cost_basis=D("500.00"))
        )

    assert await paper.take_snapshot() is None
    assert await snapshots(session_factory) == []


async def test_snapshots_older_than_90_days_are_deleted(timed_paper, session_factory, clock):
    day = 24 * 60 * 60 * 1000
    now = clock.ms
    for age_days in (91, 90, 1):
        clock.ms = now - age_days * day
        await timed_paper.take_snapshot()
    clock.ms = now

    assert await timed_paper.delete_old_snapshots() == 1

    assert [t for t, _, _ in await snapshots(session_factory)] == [now - 90 * day, now - day]


async def test_reset_deletes_snapshots(timed_paper, market, session_factory):
    await timed_paper.buy("BTCEUR", amount_eur=D("1000"))
    await timed_paper.take_snapshot()

    await timed_paper.reset()

    assert await snapshots(session_factory) == []


async def test_equity_history_in_a_period(timed_paper, session_factory, clock):
    for _ in range(3):
        await timed_paper.take_snapshot()
        clock.ms += 1_000
    first = clock.ms - 3_000

    points = await timed_paper.equity_history(first + 1_000, first + 2_000)

    assert [p.time_ms for p in points] == [first + 1_000, first + 2_000]
    assert [p.time_ms for p in await timed_paper.equity_history()] == [
        first,
        first + 1_000,
        first + 2_000,
    ]


# ---------- Background tasks ----------


async def test_start_registers_both_background_tasks(timed_paper, background):
    timed_paper.start(background)
    await settle()

    assert background.snapshot() == [
        {"name": "paper_snapshots", "running": True},
        {"name": "paper_valuation", "running": True},
    ]


@pytest.mark.parametrize("settings", [Settings(_env_file=None, paper_trading_enabled=False)])
async def test_nothing_runs_while_trading_is_switched_off(timed_paper, background):
    timed_paper.start(background)

    assert background.snapshot() == []


# ---------- Limit orders ----------


def limit_buy(amount: str = "1000") -> OrderRequest:
    return OrderRequest("BTCEUR", "buy", amount_eur=D(amount))


async def tick(paper, market, **prices: str) -> None:
    """A new price, handed to the limit order subscriber as the event bus would."""
    await market.quote(**prices)
    await paper.handle_limit_event(ticker_event(market.service))


async def stored_order(session_factory, order_id: int) -> LimitOrder:
    async with session_factory() as session:
        order = await session.get(LimitOrder, order_id)
    assert order is not None
    return order


def messages_of(manager: RecordingManager, message_type: str) -> list[dict[str, Any]]:
    return [m for m in manager.messages if m["type"] == message_type]


async def test_limit_buy_reserves_cash_with_the_fee(paper, market, session_factory, manager):
    result = await paper.place_limit_order(limit_buy(), D("48000"))

    order = result.order
    # 1000 / (48000 × 1.001) = 0.020812..., rounded down to the 0.00001 step.
    assert (order.quantity, order.notional, order.fee) == (D("0.02081"), D("998.88"), D("1.00"))
    assert (order.reserved_eur, order.status, order.virtual) == (D("999.88"), "open", True)
    assert (result.account.cash_balance, result.account.reserved_cash) == (
        D("10000.00"),
        D("999.88"),
    )
    assert result.account.available_cash == D("9000.12")
    account, positions, trades = await stored(session_factory)
    assert (account.reserved_cash, positions, trades) == (D("999.88"), [], 0)
    assert [m["type"] for m in manager.messages] == [
        "paper_limit_order_updated",
        "paper_account_updated",
    ]
    assert paper.open_limit_orders("BTCEUR")[0].id == order.id


async def test_reserved_cash_cannot_be_spent_by_another_order(paper, market):
    await paper.place_limit_order(limit_buy("9000"), D("48000"))

    market_order = await rejected(paper.buy("BTCEUR", amount_eur=D("1500")))
    limit_order = await rejected(paper.place_limit_order(limit_buy("1500"), D("47000")))

    assert (market_order.status_code, market_order.detail) == (400, "Nedovoljno sredstava")
    assert (limit_order.status_code, limit_order.detail) == (400, "Nedovoljno sredstava")


async def test_not_enough_cash_for_a_limit_buy(paper, market, session_factory, manager):
    error = await rejected(paper.place_limit_order(limit_buy("20000"), D("48000")))

    assert (error.status_code, error.detail) == (400, "Nedovoljno sredstava")
    account, _, _ = await stored(session_factory)
    assert account.reserved_cash == D("0")
    assert paper.open_limit_orders("BTCEUR") == []
    assert manager.messages == []


async def test_limit_sell_reserves_the_quantity(paper, market, session_factory):
    await paper.buy("BTCEUR", amount_eur=D("1000"))

    await paper.place_limit_order(OrderRequest("BTCEUR", "sell", all=True), D("51000"))

    _, [position], _ = await stored(session_factory)
    assert position.reserved_quantity == D("0.01998")
    sell_all = await rejected(paper.sell("BTCEUR", all=True))
    assert (sell_all.status_code, sell_all.detail) == (400, "Nedovoljna količina")


async def test_cancelling_frees_the_reservation(paper, market, session_factory, manager):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    buy = await paper.place_limit_order(limit_buy(), D("48000"))
    sell = await paper.place_limit_order(OrderRequest("BTCEUR", "sell", all=True), D("51000"))
    manager.messages.clear()

    await paper.cancel_limit_order(buy.order.id)
    result = await paper.cancel_limit_order(sell.order.id)

    assert (result.order.status, result.order.cancelled_at is not None) == ("cancelled", True)
    account, [position], _ = await stored(session_factory)
    assert (account.reserved_cash, position.reserved_quantity) == (D("0"), D("0"))
    assert paper.open_limit_orders("BTCEUR") == []
    assert [m["type"] for m in manager.messages] == [
        "paper_limit_order_updated",
        "paper_account_updated",
    ] * 2
    # Everything can be sold again.
    await paper.sell("BTCEUR", all=True)


async def test_cancelling_twice_or_an_unknown_order(paper, market):
    result = await paper.place_limit_order(limit_buy(), D("48000"))
    await paper.cancel_limit_order(result.order.id)

    again = await rejected(paper.cancel_limit_order(result.order.id))
    unknown = await rejected(paper.cancel_limit_order(999))

    assert again.status_code == 409
    assert unknown.status_code == 404


async def test_limit_buy_fills_at_the_limit_when_the_ask_reaches_it(
    paper, market, session_factory, manager
):
    placed = await paper.place_limit_order(limit_buy(), D("48000"))
    manager.messages.clear()

    await tick(paper, market, bid="47990", ask="48000.01")
    assert paper.open_limit_orders("BTCEUR") != []

    await tick(paper, market, bid="47990", ask="48000")

    order = await stored_order(session_factory, placed.order.id)
    assert (order.status, order.filled_at is not None) == ("filled", True)
    account, [position], trades = await stored(session_factory)
    # Charged exactly what was reserved; nothing stays reserved.
    assert (account.cash_balance, account.reserved_cash) == (D("9000.12"), D("0"))
    assert (position.quantity, position.cost_basis) == (D("0.02081"), D("999.88"))
    assert trades == 1
    [trade] = await paper.trades()
    assert (trade.order_type, trade.price, trade.price_source) == ("limit", D("48000"), "limit")
    assert (trade.limit_order_id, order.trade_id) == (order.id, trade.id)
    assert [m["type"] for m in manager.messages] == [
        "paper_limit_order_updated",
        "paper_trade",
        "paper_account_updated",
    ]
    assert manager.messages[0]["data"]["status"] == "filled"
    assert paper.open_limit_orders("BTCEUR") == []


async def test_limit_sell_fills_at_the_limit_when_the_bid_reaches_it(
    paper, market, session_factory
):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    request = OrderRequest("BTCEUR", "sell", all=True)
    placed = await paper.place_limit_order(request, D("51000"))

    await tick(paper, market, bid="50999.99", ask="51010")
    assert (await stored_order(session_factory, placed.order.id)).status == "open"

    await tick(paper, market, bid="51000", ask="51010")

    account, positions, _ = await stored(session_factory)
    [trade, _] = await paper.trades()
    # 0.01998 × 51000 = 1018.98, fee 1.02, cost basis 1000.00.
    assert (trade.price, trade.notional, trade.fee) == (D("51000"), D("1018.98"), D("1.02"))
    assert trade.realized_pnl == D("17.96")
    assert (account.cash_balance, positions) == (D("10017.96"), [])


async def test_last_price_decides_without_bid_and_ask(paper, market, session_factory):
    placed = await paper.place_limit_order(limit_buy(), D("48000"))

    await tick(paper, market, last="48000")

    assert (await stored_order(session_factory, placed.order.id)).status == "filled"


async def test_100_rapid_prices_fill_exactly_once(paper, market, market_service, session_factory):
    placed = await paper.place_limit_order(limit_buy(), D("48000"))
    await market.quote(bid="47000", ask="47500")
    events = [ticker_event(market_service) for _ in range(100)]

    await asyncio.gather(*(paper.handle_limit_event(event) for event in events))

    account, [position], trades = await stored(session_factory)
    assert trades == 1
    assert (account.cash_balance, position.quantity) == (D("9000.12"), D("0.02081"))
    assert (await stored_order(session_factory, placed.order.id)).status == "filled"


async def test_an_order_filled_in_the_database_is_not_filled_again(paper, market, session_factory):
    placed = await paper.place_limit_order(limit_buy(), D("48000"))
    [order] = paper.open_limit_orders("BTCEUR")
    async with session_factory() as session, session.begin():
        stored_row = await session.get(LimitOrder, placed.order.id)
        assert stored_row is not None
        stored_row.status = "filled"

    assert await paper.fill_limit_order(order) is None
    _, _, trades = await stored(session_factory)
    assert trades == 0


async def test_stale_price_does_not_fill(paper, market, session_factory):
    placed = await paper.place_limit_order(limit_buy(), D("48000"))
    await market.quote(bid="47000", ask="47500")
    market.go_stale()

    await paper.handle_limit_event(ticker_event(market.service))

    assert (await stored_order(session_factory, placed.order.id)).status == "open"
    assert len(paper.open_limit_orders("BTCEUR")) == 1


async def test_stale_price_refuses_a_new_limit_order(paper, market):
    market.go_stale()

    error = await rejected(paper.place_limit_order(limit_buy(), D("48000")))

    assert error.status_code == 503


async def test_failed_fill_leaves_the_order_open(paper, market, session_factory, monkeypatch):
    placed = await paper.place_limit_order(limit_buy(), D("48000"))

    async def broken_snapshot(session, view):
        raise RuntimeError("disk full")

    monkeypatch.setattr(paper, "_add_snapshot", broken_snapshot)
    with pytest.raises(RuntimeError):
        await tick(paper, market, bid="47000", ask="47500")

    account, positions, trades = await stored(session_factory)
    assert (account.cash_balance, account.reserved_cash) == (D("10000.00"), D("999.88"))
    assert (positions, trades) == ([], 0)
    assert (await stored_order(session_factory, placed.order.id)).status == "open"
    # Still in memory, so the next price fills it.
    monkeypatch.undo()
    await paper.handle_limit_event(ticker_event(market.service))
    assert (await stored_order(session_factory, placed.order.id)).status == "filled"


@pytest.mark.parametrize(
    ("side", "limit_price"), [("buy", "50000"), ("buy", "50001"), ("sell", "49900")]
)
async def test_limit_already_reached_is_refused(paper, market, side, limit_price):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    request = limit_buy() if side == "buy" else OrderRequest("BTCEUR", "sell", all=True)

    error = await rejected(paper.place_limit_order(request, D(limit_price)))

    assert (error.status_code, error.detail) == (
        422,
        "Limit je već dostignut – koristi tržišni nalog",
    )


async def test_limit_price_with_too_many_decimals_is_refused(paper, market):
    # BTCEUR prices have 2 decimals in the precision fixture.
    error = await rejected(paper.place_limit_order(limit_buy(), D("48000.001")))

    assert error.status_code == 422
    await paper.place_limit_order(limit_buy(), D("48000.10"))


async def test_at_most_20_open_limit_orders(paper, market):
    placed = [await paper.place_limit_order(limit_buy("20"), D("40000")) for _ in range(20)]

    error = await rejected(paper.place_limit_order(limit_buy("20"), D("40000")))

    assert (error.status_code, error.detail) == (400, "Najviše 20 otvorenih limit naloga")
    await paper.cancel_limit_order(placed[0].order.id)
    await paper.place_limit_order(limit_buy("20"), D("40000"))


async def test_reset_cancels_every_open_limit_order(paper, market, session_factory):
    await paper.buy("BTCEUR", amount_eur=D("1000"))
    buy = await paper.place_limit_order(limit_buy(), D("48000"))
    sell = await paper.place_limit_order(OrderRequest("BTCEUR", "sell", all=True), D("51000"))

    await paper.reset()

    for order_id in (buy.order.id, sell.order.id):
        assert (await stored_order(session_factory, order_id)).status == "cancelled"
    assert paper.open_limit_orders("BTCEUR") == []
    assert await paper.limit_orders() == []
    account, _, _ = await stored(session_factory)
    assert (account.cash_balance, account.reserved_cash) == (D("10000.00"), D("0.00"))
    await tick(paper, market, bid="47000", ask="47500")
    _, _, trades = await stored(session_factory)
    assert trades == 0


async def test_open_limit_orders_are_loaded_at_startup(
    paper, market, session_factory, market_service, settings, precision
):
    placed = await paper.place_limit_order(limit_buy(), D("48000"))

    restarted = PaperTradingService(session_factory, market_service, settings, precision)
    await restarted.ensure_account()

    assert [order.id for order in restarted.open_limit_orders("BTCEUR")] == [placed.order.id]


async def test_limit_orders_are_not_filled_while_trading_is_switched_off(
    paper, market, settings, session_factory
):
    placed = await paper.place_limit_order(limit_buy(), D("48000"))
    settings.paper_trading_enabled = False

    await tick(paper, market, bid="47000", ask="47500")

    assert (await stored_order(session_factory, placed.order.id)).status == "open"


# ---------- Stop-loss and take-profit ----------


async def exit_tick(paper, market, **prices: str) -> None:
    """A new price, handed to the exit level subscriber as the event bus would."""
    await market.quote(**prices)
    await paper.handle_exit_event(ticker_event(market.service))


async def bought(paper) -> None:
    # 0.01998 BTC for 1000.00 EUR at the fixture's ask of 50000 (bid 49900).
    await paper.buy("BTCEUR", amount_eur=D("1000"))


async def test_setting_and_removing_exit_levels(paper, market, session_factory, manager):
    await bought(paper)
    manager.messages.clear()

    view = await paper.set_exits("BTCEUR", D("45000"), D("55000"))

    assert (view.stop_loss_price, view.take_profit_price) == (D("45000"), D("55000"))
    _, [position], _ = await stored(session_factory)
    assert (position.stop_loss_price, position.take_profit_price) == (D("45000"), D("55000"))
    assert paper.exit_levels("BTCEUR") == paper_trading_service.ExitLevels(D("45000"), D("55000"))
    assert [m["type"] for m in manager.messages] == ["paper_account_updated"]
    [sent] = manager.messages[0]["data"]["positions"]
    assert (sent["stop_loss_price"], sent["take_profit_price"]) == ("45000", "55000")

    # Each call replaces both levels: a missing one is removed.
    view = await paper.set_exits("BTCEUR", D("46000"), None)
    assert (view.stop_loss_price, view.take_profit_price) == (D("46000"), None)
    view = await paper.set_exits("BTCEUR", None, None)

    assert (view.stop_loss_price, view.take_profit_price) == (None, None)
    _, [position], _ = await stored(session_factory)
    assert (position.stop_loss_price, position.take_profit_price) == (None, None)
    assert paper.exit_levels("BTCEUR") is None


@pytest.mark.parametrize(
    ("stop_loss", "take_profit", "detail"),
    [
        ("49900", None, "Stop-loss mora biti ispod trenutne cene (49900)"),
        ("50500", None, "Stop-loss mora biti ispod trenutne cene (49900)"),
        (None, "49900", "Take-profit mora biti iznad trenutne cene (49900)"),
        ("45000", "49000", "Take-profit mora biti iznad trenutne cene (49900)"),
        ("45000.001", None, "Stop-loss može imati najviše 2 decimala"),
        (None, "55000.001", "Take-profit može imati najviše 2 decimala"),
    ],
)
async def test_invalid_exit_levels_are_refused(
    paper, market, session_factory, manager, stop_loss, take_profit, detail
):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("40000"), D("60000"))
    manager.messages.clear()

    error = await rejected(
        paper.set_exits(
            "BTCEUR",
            None if stop_loss is None else D(stop_loss),
            None if take_profit is None else D(take_profit),
        )
    )

    assert (error.status_code, error.detail) == (422, detail)
    # Nothing changed.
    _, [position], _ = await stored(session_factory)
    assert (position.stop_loss_price, position.take_profit_price) == (D("40000"), D("60000"))
    assert manager.messages == []


async def test_refused_exit_level_shows_the_price_without_trailing_zeros(paper, market):
    await bought(paper)
    await market.quote(bid="42817.75000000", ask="42817.76000000")

    error = await rejected(paper.set_exits("BTCEUR", D("43000"), None))

    assert error.detail == "Stop-loss mora biti ispod trenutne cene (42817.75)"


async def test_exit_levels_need_a_position_and_a_live_price(paper, market):
    missing = await rejected(paper.set_exits("BTCEUR", D("45000"), None))
    await bought(paper)
    market.go_stale()
    stale = await rejected(paper.set_exits("BTCEUR", D("45000"), None))

    assert (missing.status_code, missing.detail) == (404, "Nema otvorene pozicije za BTCEUR")
    assert stale.status_code == 503
    # Removing the levels checks no price.
    await paper.set_exits("BTCEUR", None, None)


async def test_stop_loss_sells_everything_at_the_bid_on_its_level(
    paper, market, session_factory, manager
):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), D("55000"))
    manager.messages.clear()

    await exit_tick(paper, market, bid="45000.01", ask="45010")
    assert paper.exit_levels("BTCEUR") is not None
    assert manager.messages == []

    await exit_tick(paper, market, bid="45000", ask="45010")

    account, positions, trades = await stored(session_factory)
    [trade, _] = await paper.trades()
    assert (trade.order_type, trade.side, trade.quantity) == ("stop_loss", "sell", D("0.01998"))
    # 0.01998 × 45000 = 899.10, fee 0.90; cost basis 1000.00.
    assert (trade.price, trade.price_source, trade.fee) == (D("45000"), "bid", D("0.90"))
    assert trade.realized_pnl == D("-101.80")
    assert (account.cash_balance, positions, trades) == (D("9898.20"), [], 2)
    assert paper.exit_levels("BTCEUR") is None
    assert [m["type"] for m in manager.messages] == ["paper_trade", "paper_account_updated"]
    assert manager.messages[0]["data"]["order_type"] == "stop_loss"


async def test_take_profit_sells_everything_at_the_bid_on_its_level(paper, market, session_factory):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), D("55000"))

    await exit_tick(paper, market, bid="54999.99", ask="55010")
    assert paper.exit_levels("BTCEUR") is not None

    await exit_tick(paper, market, bid="55000", ask="55010")

    _, positions, _ = await stored(session_factory)
    [trade, _] = await paper.trades()
    assert (trade.order_type, trade.price, trade.quantity) == (
        "take_profit",
        D("55000"),
        D("0.01998"),
    )
    assert positions == []


async def test_100_rapid_prices_execute_an_exit_exactly_once(
    paper, market, market_service, session_factory
):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), None)
    await market.quote(bid="44000", ask="44010")
    events = [ticker_event(market_service) for _ in range(100)]

    await asyncio.gather(*(paper.handle_exit_event(event) for event in events))

    _, positions, trades = await stored(session_factory)
    assert (positions, trades) == ([], 2)
    [sell, _] = await paper.trades()
    assert sell.quantity == D("0.01998")


async def test_an_exit_already_gone_in_the_database_is_not_executed(paper, market, session_factory):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), None)
    async with session_factory() as session, session.begin():
        await session.execute(update(Position).values(stop_loss_price=None))

    assert await paper.trigger_exit("BTCEUR", "stop_loss") is None
    _, [position], trades = await stored(session_factory)
    assert (position.quantity, trades) == (D("0.01998"), 1)


async def test_stale_price_never_triggers_an_exit(paper, market, session_factory):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), D("55000"))
    await market.quote(bid="44000", ask="44010")
    market.go_stale()

    await paper.handle_exit_event(ticker_event(market.service))

    _, [position], trades = await stored(session_factory)
    assert (position.stop_loss_price, trades) == (D("45000"), 1)
    assert paper.exit_levels("BTCEUR") is not None


async def test_exit_cancels_the_sell_limit_orders_first(paper, market, session_factory, manager):
    await bought(paper)
    sell = await paper.place_limit_order(
        OrderRequest("BTCEUR", "sell", quantity=D("0.01")), D("51000")
    )
    buy = await paper.place_limit_order(limit_buy(), D("40000"))
    await paper.set_exits("BTCEUR", D("45000"), None)
    manager.messages.clear()

    await exit_tick(paper, market, bid="45000", ask="45010")

    assert (await stored_order(session_factory, sell.order.id)).status == "cancelled"
    # A buy of the pair has nothing to do with the position and stays open.
    assert (await stored_order(session_factory, buy.order.id)).status == "open"
    assert [order.id for order in paper.open_limit_orders("BTCEUR")] == [buy.order.id]
    account, positions, _ = await stored(session_factory)
    [trade, _] = await paper.trades()
    # The reserved quantity is sold too.
    assert (trade.quantity, positions) == (D("0.01998"), [])
    assert account.reserved_cash == buy.order.reserved_eur
    assert [m["type"] for m in manager.messages] == [
        "paper_limit_order_updated",
        "paper_trade",
        "paper_account_updated",
    ]
    assert manager.messages[0]["data"]["status"] == "cancelled"


async def test_a_new_buy_does_not_inherit_old_exit_levels(paper, market, session_factory):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), None)
    await exit_tick(paper, market, bid="45000", ask="45010")

    await paper.buy("BTCEUR", amount_eur=D("500"))
    await exit_tick(paper, market, bid="44000", ask="44010")

    _, [position], trades = await stored(session_factory)
    assert (position.stop_loss_price, position.take_profit_price) == (None, None)
    assert paper.exit_levels("BTCEUR") is None
    assert trades == 3


async def test_reset_removes_exit_levels(paper, market, session_factory):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), D("55000"))

    await paper.reset()

    assert paper.exit_levels("BTCEUR") is None
    await bought(paper)
    _, [position], _ = await stored(session_factory)
    assert (position.stop_loss_price, position.take_profit_price) == (None, None)
    await exit_tick(paper, market, bid="44000", ask="44010")
    _, _, trades = await stored(session_factory)
    assert trades == 1


async def test_failed_exit_keeps_the_levels(paper, market, session_factory, monkeypatch):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), None)

    async def broken_snapshot(session, view):
        raise RuntimeError("disk full")

    monkeypatch.setattr(paper, "_add_snapshot", broken_snapshot)
    with pytest.raises(RuntimeError):
        await exit_tick(paper, market, bid="44000", ask="44010")

    _, [position], trades = await stored(session_factory)
    assert (position.stop_loss_price, position.quantity, trades) == (D("45000"), D("0.01998"), 1)
    # Still in memory, so the next price sells.
    monkeypatch.undo()
    await paper.handle_exit_event(ticker_event(market.service))
    _, positions, _ = await stored(session_factory)
    assert positions == []


async def test_exit_levels_are_loaded_at_startup(
    paper, market, session_factory, market_service, settings, precision
):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), None)

    restarted = PaperTradingService(session_factory, market_service, settings, precision)
    await restarted.ensure_account()

    assert restarted.exit_levels("BTCEUR") == paper_trading_service.ExitLevels(D("45000"), None)


async def test_exits_do_not_run_while_trading_is_switched_off(
    paper, market, settings, session_factory
):
    await bought(paper)
    await paper.set_exits("BTCEUR", D("45000"), None)
    settings.paper_trading_enabled = False

    await exit_tick(paper, market, bid="44000", ask="44010")

    _, [position], _ = await stored(session_factory)
    assert position.quantity == D("0.01998")
