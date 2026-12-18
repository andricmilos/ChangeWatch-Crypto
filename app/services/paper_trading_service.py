"""Virtual trading with made-up EUR at live Binance prices (SPEC 17).

No order ever leaves the server: prices come from MarketDataService's memory and every
change is a row in SQLite.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

from pydantic import BaseModel
from sqlalchemy import ColumnElement, Float, Integer, case, delete, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from app.config import Settings
from app.models.paper import (
    ACCOUNT_ID,
    EquitySnapshot,
    LimitOrder,
    Position,
    Trade,
    VirtualAccount,
)
from app.schemas.convert import PriceType
from app.schemas.market import MarketTicker
from app.schemas.paper import (
    AccountView,
    LimitOrderOut,
    LimitOrderResult,
    MarketOrderResult,
    MostTraded,
    OrderPreview,
    OrderType,
    PaperConfig,
    PositionView,
    PriceSource,
    SellHighlight,
    Side,
    TradeOut,
    TradeStats,
)
from app.services import paper_math
from app.services.background import BackgroundTasks
from app.services.converter import pick_price
from app.services.exchange_client import is_high_spread, ms_to_datetime
from app.services.market_data_service import MarketDataService, MarketEvent
from app.services.paper_math import BuyFill, OrderRejected, SellFill
from app.services.precision_service import PrecisionService
from app.websocket.manager import ConnectionManager

logger = logging.getLogger(__name__)

TRADING_DISABLED = "Virtuelno trgovanje je isključeno na ovom serveru"
ZERO_EUR = Decimal("0.00")
WIN_RATE_STEP = Decimal("0.1")
SNAPSHOT_INTERVAL_SECONDS = 5 * 60
SNAPSHOT_RETENTION_MS = 90 * 24 * 60 * 60 * 1000
# Price ticks refresh the browsers' valuation at most this often.
VALUATION_INTERVAL_SECONDS = 1.0
MAX_OPEN_LIMIT_ORDERS = 20
TOO_MANY_LIMIT_ORDERS = f"Najviše {MAX_OPEN_LIMIT_ORDERS} otvorenih limit naloga"
LIMIT_ORDER_NOT_FOUND = "Limit nalog ne postoji"
LIMIT_ORDER_NOT_OPEN = "Limit nalog više nije otvoren"
TRADE_NOT_FOUND = "Trgovanje ne postoji"
# The reason of an exit level's sell, so the history says why it happened.
EXIT_REASONS: dict[OrderType, str] = {"stop_loss": "Stop-loss", "take_profit": "Take-profit"}
STOP_LOSS_NOT_BELOW = "Stop-loss mora biti ispod trenutne cene ({price})"
TAKE_PROFIT_NOT_ABOVE = "Take-profit mora biti iznad trenutne cene ({price})"
# Limit price decimals while the pair's metadata is not loaded yet (SPEC 17.4).
DEFAULT_PRICE_DECIMALS = 8


def now_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class OrderRequest:
    """A market order: a buy by amount_eur or quantity, a sell by quantity or all."""

    symbol: str
    side: Side
    amount_eur: Decimal | None = None
    quantity: Decimal | None = None
    all: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class Quote:
    request: OrderRequest
    price: Decimal
    price_source: PriceSource
    fill: BuyFill | SellFill

    @property
    def cash_change(self) -> Decimal:
        if isinstance(self.fill, BuyFill):
            return -self.fill.total
        return self.fill.proceeds

    @property
    def realized_pnl(self) -> Decimal | None:
        return self.fill.realized_pnl if isinstance(self.fill, SellFill) else None


@dataclass(frozen=True)
class ExitLevels:
    """A position's stop-loss and take-profit (SPEC 17.9a); either may be None."""

    stop_loss: Decimal | None
    take_profit: Decimal | None

    def triggered(self, price: Decimal) -> OrderType | None:
        """Which level the sell price has reached, if any; the stop-loss is checked first."""
        if self.stop_loss is not None and price <= self.stop_loss:
            return "stop_loss"
        if self.take_profit is not None and price >= self.take_profit:
            return "take_profit"
        return None

    def price_of(self, kind: OrderType) -> Decimal | None:
        return self.stop_loss if kind == "stop_loss" else self.take_profit


@dataclass(frozen=True)
class LimitFill:
    order: LimitOrderOut
    trade: TradeOut
    account: AccountView


class PaperTradingService:
    """The one shared virtual account: market and limit orders, positions, history and reset."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        market_service: MarketDataService,
        settings: Settings,
        precision_service: PrecisionService | None = None,
        manager: ConnectionManager | None = None,
        *,
        clock: Callable[[], int] = now_ms,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.session_factory = session_factory
        self.market_service = market_service
        self.settings = settings
        self.precision_service = precision_service
        self.manager = manager
        # Injectable so tests control time: clock gives UTC milliseconds, sleep paces the
        # background loops.
        self.clock = clock
        self.sleep = sleep
        # Every change goes through this lock, so a balance check, the price read and the
        # write can never interleave with another order (one process, SPEC 16.4).
        self._lock = asyncio.Lock()
        # Pairs with a position, so a price tick of any other pair costs nothing.
        self._held: set[str] = set()
        # symbol -> open limit orders, oldest first; kept in memory so a tick never has to
        # read the database (like alerts).
        self._open_orders: dict[str, list[LimitOrder]] = {}
        # symbol -> exit levels of the positions that have any, for the same reason.
        self._exits: dict[str, ExitLevels] = {}
        self._valuation_due = asyncio.Event()

    @property
    def fee_rate(self) -> Decimal:
        return self.settings.paper_fee_percent / 100

    def config(self) -> PaperConfig:
        return PaperConfig(
            enabled=self.settings.paper_trading_enabled,
            starting_balance=self.settings.paper_starting_balance,
            fee_percent=self.settings.paper_fee_percent,
            min_order_eur=self.settings.paper_min_order_eur,
        )

    async def ensure_account(self) -> None:
        """Creates the shared account at startup if it does not exist yet and loads the open
        limit orders."""
        async with self.session_factory() as session, session.begin():
            await self._load_account(session)
            positions = await self._load_positions(session)
            self._held = {p.symbol for p in positions}
            self._exits = _exit_map(positions)
            query = (
                select(LimitOrder)
                .where(LimitOrder.account_id == ACCOUNT_ID, LimitOrder.status == "open")
                .order_by(LimitOrder.id)
            )
            self._open_orders = {}
            for order in await session.scalars(query):
                self._open_orders.setdefault(order.symbol, []).append(order)

    def open_limit_orders(self, symbol: str) -> list[LimitOrder]:
        return list(self._open_orders.get(symbol, []))

    def exit_levels(self, symbol: str) -> ExitLevels | None:
        return self._exits.get(symbol)

    # ---------- Background tasks ----------

    def start(self, background: BackgroundTasks) -> None:
        """Starts the snapshot and live valuation loops in `background`, which also stops
        them; nothing runs while trading is off."""
        if not self.settings.paper_trading_enabled:
            return
        background.start("paper_snapshots", self.run_snapshots())
        background.start("paper_valuation", self.run_valuation_updates())

    async def handle_event(self, event: MarketEvent) -> None:
        """MarketDataService subscriber: a new price of a held pair makes a valuation due."""
        if event["type"] == "ticker" and event["data"].symbol in self._held:
            self._valuation_due.set()

    async def run_valuation_updates(
        self, interval_seconds: float = VALUATION_INTERVAL_SECONDS
    ) -> None:
        """Background task: sends the revalued account after price changes, at most once per
        `interval_seconds`; ticks arriving in between are folded into the next update."""
        while True:
            await self._valuation_due.wait()
            self._valuation_due.clear()
            if not self._held:
                continue
            try:
                await self._broadcast("paper_account_updated", await self.account())
            # Logged and retried with the next tick; the app keeps running.
            except Exception:
                logger.exception("Failed to send the virtual account valuation")
            await self.sleep(interval_seconds)

    async def run_snapshots(self, interval_seconds: float = SNAPSHOT_INTERVAL_SECONDS) -> None:
        """Background task: an equity snapshot and old-snapshot cleanup every interval."""
        while True:
            try:
                await self.take_snapshot()
                await self.delete_old_snapshots()
            # Logged and retried on the next run; the app keeps running.
            except Exception:
                logger.exception("Failed to store the virtual account snapshot")
            await self.sleep(interval_seconds)

    async def take_snapshot(self) -> EquitySnapshot | None:
        """Stores the current equity; None (nothing stored) while a held pair has no price."""
        async with self.session_factory() as session, session.begin():
            return await self._add_snapshot(session, await self._account_view(session))

    async def delete_old_snapshots(self) -> int:
        cutoff = self.clock() - SNAPSHOT_RETENTION_MS
        async with self.session_factory() as session, session.begin():
            result = await session.execute(
                delete(EquitySnapshot).where(
                    EquitySnapshot.account_id == ACCOUNT_ID, EquitySnapshot.time_ms < cutoff
                )
            )
        deleted: int = getattr(result, "rowcount", 0) or 0
        if deleted:
            logger.info("Deleted %d virtual equity snapshot(s) older than 90 days", deleted)
        return deleted

    # ---------- Orders ----------

    async def buy(
        self, symbol: str, *, amount_eur: Decimal | None = None, quantity: Decimal | None = None
    ) -> MarketOrderResult:
        return await self.execute(
            OrderRequest(symbol=symbol, side="buy", amount_eur=amount_eur, quantity=quantity)
        )

    async def sell(
        self, symbol: str, *, quantity: Decimal | None = None, all: bool = False
    ) -> MarketOrderResult:
        return await self.execute(
            OrderRequest(symbol=symbol, side="sell", quantity=quantity, all=all)
        )

    async def preview(self, request: OrderRequest) -> OrderPreview:
        """What execute() would do at the current price, without changing anything."""
        self._require_enabled()
        # Never committed: closing the session rolls back, so not even a newly created
        # account is stored.
        async with self.session_factory() as session:
            account = await self._load_account(session)
            position = await self._load_position(session, request.symbol)
            quote = self._quote(request, account, position)
            # Read right after the quote, so the spread belongs to the same ticker.
            ticker = self.market_service.ticker(request.symbol)
        spread_pct = None if ticker is None else ticker.spread_percent
        return OrderPreview(
            symbol=request.symbol,
            side=request.side,
            quantity=quote.fill.quantity,
            price=quote.price,
            price_source=quote.price_source,
            notional=quote.fill.notional,
            fee=quote.fill.fee,
            cash_change=quote.cash_change,
            realized_pnl=quote.realized_pnl,
            cash_after=account.cash_balance + quote.cash_change,
            spread_percent=spread_pct,
            high_spread=is_high_spread(spread_pct, self.settings.spread_warning_percent),
        )

    async def execute(self, request: OrderRequest) -> MarketOrderResult:
        """Runs a market order in one transaction: cash, position and trade, or nothing."""
        self._require_enabled()
        async with self._lock:
            async with self.session_factory() as session:
                async with session.begin():
                    account = await self._load_account(session)
                    position = await self._load_position(session, request.symbol)
                    quote = self._quote(request, account, position)
                    trade = await self._apply(session, quote, account, position)
                    view = await self._account_view(session)
                    # In the same transaction: the trade and its snapshot are stored together.
                    await self._add_snapshot(session, view)
                result = MarketOrderResult(trade=TradeOut.model_validate(trade), account=view)
            self._remember_positions(view)
            await self._broadcast("paper_trade", result.trade)
            await self._broadcast("paper_account_updated", result.account)
        logger.info(
            "Virtual %s %s %s at %s (%s)",
            request.side,
            trade.quantity,
            request.symbol,
            trade.price,
            trade.price_source,
        )
        return result

    async def reset(self) -> AccountView:
        """Back to the configured starting balance; positions and history are deleted."""
        self._require_enabled()
        async with self._lock:
            async with self.session_factory() as session:
                async with session.begin():
                    account = await self._load_account(session)
                    # Kept as history, but nothing stays reserved for them any more.
                    await session.execute(
                        update(LimitOrder)
                        .where(LimitOrder.account_id == ACCOUNT_ID, LimitOrder.status == "open")
                        .values(status="cancelled", cancelled_at=datetime.now(UTC))
                    )
                    await session.execute(delete(Trade).where(Trade.account_id == ACCOUNT_ID))
                    await session.execute(delete(Position).where(Position.account_id == ACCOUNT_ID))
                    await session.execute(
                        delete(EquitySnapshot).where(EquitySnapshot.account_id == ACCOUNT_ID)
                    )
                    # The current setting, so a changed PAPER_STARTING_BALANCE applies here.
                    account.starting_balance = self._starting_balance()
                    account.cash_balance = self._starting_balance()
                    account.reserved_cash = ZERO_EUR
                    account.reset_at = datetime.now(UTC)
                    account.reset_count += 1
                view = await self._account_view(session)
            self._held = set()
            self._open_orders = {}
            self._exits = {}
            await self._broadcast("paper_reset", view)
            await self._broadcast("paper_account_updated", view)
        logger.info("Virtual account reset to %s EUR", view.starting_balance)
        return view

    # ---------- Limit orders ----------

    async def place_limit_order(
        self, request: OrderRequest, limit_price: Decimal
    ) -> LimitOrderResult:
        """Stores an open limit order and reserves its cash (buy) or quantity (sell)."""
        self._require_enabled()
        async with self._lock:
            async with self.session_factory() as session:
                async with session.begin():
                    open_count = await session.scalar(
                        select(func.count())
                        .select_from(LimitOrder)
                        .where(LimitOrder.account_id == ACCOUNT_ID, LimitOrder.status == "open")
                    )
                    if (open_count or 0) >= MAX_OPEN_LIMIT_ORDERS:
                        raise OrderRejected(400, TOO_MANY_LIMIT_ORDERS)
                    account = await self._load_account(session)
                    position = await self._load_position(session, request.symbol)
                    order = self._new_limit_order(request, limit_price, account, position)
                    session.add(order)
                    await session.flush()
                    view = await self._account_view(session)
                result = LimitOrderResult(order=LimitOrderOut.model_validate(order), account=view)
            self._open_orders.setdefault(order.symbol, []).append(order)
            await self._broadcast("paper_limit_order_updated", result.order)
            await self._broadcast("paper_account_updated", result.account)
        logger.info(
            "Virtual limit %s %s %s at %s placed (order %s)",
            order.side,
            order.quantity,
            order.symbol,
            order.limit_price,
            order.id,
        )
        return result

    async def cancel_limit_order(self, order_id: int) -> LimitOrderResult:
        """Cancels an open limit order and frees what it reserved."""
        self._require_enabled()
        async with self._lock:
            async with self.session_factory() as session:
                async with session.begin():
                    order = await session.get(LimitOrder, order_id)
                    if order is None or order.account_id != ACCOUNT_ID:
                        raise OrderRejected(404, LIMIT_ORDER_NOT_FOUND)
                    if order.status != "open":
                        raise OrderRejected(409, LIMIT_ORDER_NOT_OPEN)
                    account = await self._load_account(session)
                    position = await self._load_position(session, order.symbol)
                    _release(order, account, position)
                    order.status = "cancelled"
                    order.cancelled_at = datetime.now(UTC)
                    view = await self._account_view(session)
                result = LimitOrderResult(order=LimitOrderOut.model_validate(order), account=view)
            self._forget(order.symbol, order.id)
            await self._broadcast("paper_limit_order_updated", result.order)
            await self._broadcast("paper_account_updated", result.account)
        logger.info("Virtual limit order %s cancelled", order_id)
        return result

    async def handle_limit_event(self, event: MarketEvent) -> None:
        """MarketDataService subscriber ("keep_all", so even a short price spike is seen):
        fills every open limit order of the pair whose price the ticker reached."""
        if event["type"] != "ticker" or not self.settings.paper_trading_enabled:
            return
        ticker: MarketTicker = event["data"]
        if not self._open_orders.get(ticker.symbol):
            return
        # A stale price never fills an order, as it never fires an alert.
        if self.market_service.freshness(ticker.symbol) != "live":
            return
        for order in self.open_limit_orders(ticker.symbol):
            _, price = pick_price(ticker, buying=order.side == "buy")
            if paper_math.limit_reached(order.side, order.limit_price, price):
                await self.fill_limit_order(order)

    async def fill_limit_order(self, order: LimitOrder) -> LimitFill | None:
        """Executes the order at its limit price, exactly once; None if it was not open."""
        orders = self._open_orders.get(order.symbol, [])
        if order not in orders:
            return None
        # Out of memory first, so the next tick does not try this order again.
        orders.remove(order)
        try:
            return await self._fill(order)
        except Exception:
            # The transaction was rolled back, so the order is still open; the next tick
            # tries again.
            self._open_orders.setdefault(order.symbol, []).append(order)
            raise

    async def _fill(self, order: LimitOrder) -> LimitFill | None:
        async with self._lock:
            async with self.session_factory() as session:
                async with session.begin():
                    # The database decides: only one UPDATE can still see status = 'open'.
                    claimed = cast(
                        CursorResult[Any],
                        await session.execute(
                            update(LimitOrder)
                            .where(LimitOrder.id == order.id, LimitOrder.status == "open")
                            .values(status="filled", filled_at=datetime.now(UTC))
                        ),
                    )
                    if claimed.rowcount == 0:
                        return None
                    stored = await session.get(LimitOrder, order.id, populate_existing=True)
                    if stored is None:
                        return None
                    account = await self._load_account(session)
                    position = await self._load_position(session, stored.symbol)
                    _release(stored, account, position)
                    quote = Quote(
                        request=OrderRequest(
                            symbol=stored.symbol,
                            side=_side(stored.side),
                            quantity=stored.quantity,
                            reason=stored.reason,
                        ),
                        price=stored.limit_price,
                        price_source="limit",
                        fill=_limit_fill(stored, position),
                    )
                    trade = await self._apply(
                        session, quote, account, position, "limit", limit_order_id=stored.id
                    )
                    stored.trade_id = trade.id
                    view = await self._account_view(session)
                    await self._add_snapshot(session, view)
                result = LimitFill(
                    order=LimitOrderOut.model_validate(stored),
                    trade=TradeOut.model_validate(trade),
                    account=view,
                )
            self._remember_positions(view)
            await self._broadcast("paper_limit_order_updated", result.order)
            await self._broadcast("paper_trade", result.trade)
            await self._broadcast("paper_account_updated", result.account)
        logger.info(
            "Virtual limit %s %s %s filled at %s (order %s)",
            stored.side,
            stored.quantity,
            stored.symbol,
            stored.limit_price,
            stored.id,
        )
        return result

    def _new_limit_order(
        self,
        request: OrderRequest,
        limit_price: Decimal,
        account: VirtualAccount,
        position: Position | None,
    ) -> LimitOrder:
        self._require_supported(request.symbol)
        self._check_price_decimals(request.symbol, limit_price)
        _, market_price = self._execution_price(request.symbol, request.side)
        # It would fill on the next tick at a worse price than the market's: a market order.
        if paper_math.limit_reached(request.side, limit_price, market_price):
            raise OrderRejected(422, paper_math.LIMIT_ALREADY_REACHED)
        fill = self._fill_at(request, limit_price, account, position)
        reserved_eur = ZERO_EUR
        if isinstance(fill, BuyFill):
            reserved_eur = fill.total
            account.reserved_cash += reserved_eur
        elif position is not None:
            position.reserved_quantity += fill.quantity
        return LimitOrder(
            account_id=ACCOUNT_ID,
            symbol=request.symbol,
            side=request.side,
            limit_price=limit_price,
            quantity=fill.quantity,
            notional=fill.notional,
            fee=fill.fee,
            reserved_eur=reserved_eur,
            status="open",
            reason=request.reason,
        )

    def _check_price_decimals(self, symbol: str, price: Decimal, label: str = "Limit cena") -> None:
        decimals = None
        if self.precision_service is not None:
            decimals = self.precision_service.price_decimals(symbol)
        if decimals is None:
            decimals = DEFAULT_PRICE_DECIMALS
        exponent = price.normalize().as_tuple().exponent
        if isinstance(exponent, int) and -exponent > decimals:
            raise OrderRejected(422, f"{label} može imati najviše {decimals} decimala")

    def _forget(self, symbol: str, order_id: int) -> None:
        orders = self._open_orders.get(symbol, [])
        self._open_orders[symbol] = [order for order in orders if order.id != order_id]

    async def limit_orders(
        self, status: str | None = "open", symbol: str | None = None, limit: int = 50
    ) -> list[LimitOrder]:
        """Newest first; status None lists every status."""
        query = select(LimitOrder).where(LimitOrder.account_id == ACCOUNT_ID)
        if status is not None:
            query = query.where(LimitOrder.status == status)
        if symbol is not None:
            query = query.where(LimitOrder.symbol == symbol)
        query = query.order_by(LimitOrder.id.desc()).limit(limit)
        async with self.session_factory() as session:
            return list(await session.scalars(query))

    # ---------- Trade reasons ----------

    async def set_trade_reason(self, trade_id: int, reason: str | None) -> TradeOut:
        """Changes only the reason of a trade; amounts, price and quantity stay as executed."""
        self._require_enabled()
        async with self.session_factory() as session, session.begin():
            trade = await session.get(Trade, trade_id)
            if trade is None or trade.account_id != ACCOUNT_ID:
                raise OrderRejected(404, TRADE_NOT_FOUND)
            trade.reason = reason
            await session.flush()
            result = TradeOut.model_validate(trade)
        logger.info("Virtual trade %s reason changed", trade_id)
        return result

    # ---------- Stop-loss and take-profit ----------

    async def set_exits(
        self, symbol: str, stop_loss: Decimal | None, take_profit: Decimal | None
    ) -> PositionView:
        """Replaces both exit levels of a position; None removes a level (SPEC 17.9a)."""
        self._require_enabled()
        async with self._lock:
            async with self.session_factory() as session, session.begin():
                self._require_supported(symbol)
                position = await self._load_position(session, symbol)
                if position is None:
                    raise OrderRejected(404, f"Nema otvorene pozicije za {symbol}")
                for level, label in ((stop_loss, "Stop-loss"), (take_profit, "Take-profit")):
                    if level is not None:
                        self._check_price_decimals(symbol, level, label)
                if stop_loss is not None or take_profit is not None:
                    # Checked against the live sell price, the one that will trigger it.
                    _, price = self._execution_price(symbol, "sell")
                    # "42817.75000000" reads as "42817.75" in the message.
                    shown = f"{price.normalize():f}"
                    if stop_loss is not None and stop_loss >= price:
                        raise OrderRejected(422, STOP_LOSS_NOT_BELOW.format(price=shown))
                    if take_profit is not None and take_profit <= price:
                        raise OrderRejected(422, TAKE_PROFIT_NOT_ABOVE.format(price=shown))
                position.stop_loss_price = stop_loss
                position.take_profit_price = take_profit
                await session.flush()
                view = await self._account_view(session)
            self._remember_positions(view)
            await self._broadcast("paper_account_updated", view)
        logger.info(
            "Virtual exit levels of %s: stop-loss %s, take-profit %s",
            symbol,
            stop_loss,
            take_profit,
        )
        return next(p for p in view.positions if p.symbol == symbol)

    async def handle_exit_event(self, event: MarketEvent) -> None:
        """MarketDataService subscriber ("keep_all", like limit orders): sells the whole
        position when the ticker's sell price reaches its stop-loss or take-profit."""
        if event["type"] != "ticker" or not self.settings.paper_trading_enabled:
            return
        ticker: MarketTicker = event["data"]
        levels = self._exits.get(ticker.symbol)
        if levels is None:
            return
        # A stale price never triggers an exit, as it never fills a limit order.
        if self.market_service.freshness(ticker.symbol) != "live":
            return
        _, price = pick_price(ticker, buying=False)
        kind = levels.triggered(price)
        if kind is not None:
            await self.trigger_exit(ticker.symbol, kind)

    async def trigger_exit(self, symbol: str, kind: OrderType) -> MarketOrderResult | None:
        """Sells the whole position for its exit level, exactly once; None if the level is
        no longer set (already executed, changed or removed)."""
        levels = self._exits.get(symbol)
        level = None if levels is None else levels.price_of(kind)
        if levels is None or level is None:
            return None
        # Out of memory first, so the next tick does not trigger it again.
        del self._exits[symbol]
        try:
            return await self._exit(symbol, kind, level)
        except Exception:
            # The transaction was rolled back, so the levels are still stored; the next tick
            # tries again.
            self._exits.setdefault(symbol, levels)
            raise

    async def _exit(self, symbol: str, kind: OrderType, level: Decimal) -> MarketOrderResult | None:
        column = Position.stop_loss_price if kind == "stop_loss" else Position.take_profit_price
        async with self._lock:
            async with self.session_factory() as session:
                async with session.begin():
                    # The database decides: only one UPDATE can still see the same level, and a
                    # level the user changed meanwhile is not executed.
                    claimed = cast(
                        CursorResult[Any],
                        await session.execute(
                            update(Position)
                            .where(
                                Position.account_id == ACCOUNT_ID,
                                Position.symbol == symbol,
                                column == level,
                            )
                            .values(stop_loss_price=None, take_profit_price=None)
                        ),
                    )
                    if claimed.rowcount == 0:
                        return None
                    account = await self._load_account(session)
                    position = await self._load_position(session, symbol)
                    # Their quantity is part of "everything", so they give way first.
                    cancelled = await self._cancel_sell_limit_orders(
                        session, symbol, account, position
                    )
                    request = OrderRequest(
                        symbol=symbol, side="sell", all=True, reason=EXIT_REASONS[kind]
                    )
                    quote = self._quote(request, account, position)
                    trade = await self._apply(session, quote, account, position, kind)
                    view = await self._account_view(session)
                    await self._add_snapshot(session, view)
                result = MarketOrderResult(trade=TradeOut.model_validate(trade), account=view)
                cancelled_out = [LimitOrderOut.model_validate(order) for order in cancelled]
            for order in cancelled:
                self._forget(order.symbol, order.id)
            self._remember_positions(view)
            for order_out in cancelled_out:
                await self._broadcast("paper_limit_order_updated", order_out)
            await self._broadcast("paper_trade", result.trade)
            await self._broadcast("paper_account_updated", result.account)
        logger.info(
            "Virtual %s of %s at %s: sold %s at %s",
            kind,
            symbol,
            level,
            trade.quantity,
            trade.price,
        )
        return result

    async def _cancel_sell_limit_orders(
        self,
        session: AsyncSession,
        symbol: str,
        account: VirtualAccount,
        position: Position | None,
    ) -> list[LimitOrder]:
        """Cancels the pair's open sell limit orders and frees their quantity."""
        orders = list(
            await session.scalars(
                select(LimitOrder).where(
                    LimitOrder.account_id == ACCOUNT_ID,
                    LimitOrder.symbol == symbol,
                    LimitOrder.side == "sell",
                    LimitOrder.status == "open",
                )
            )
        )
        for order in orders:
            _release(order, account, position)
            order.status = "cancelled"
            order.cancelled_at = datetime.now(UTC)
        await session.flush()
        return orders

    # ---------- Reads ----------

    async def account(self) -> AccountView:
        async with self.session_factory() as session, session.begin():
            return await self._account_view(session)

    async def positions(self) -> list[PositionView]:
        async with self.session_factory() as session, session.begin():
            return [self._position_view(p) for p in await self._load_positions(session)]

    async def equity_history(
        self, from_ms: int | None = None, to_ms: int | None = None
    ) -> list[EquitySnapshot]:
        """Snapshots oldest first, both ends inclusive."""
        query = select(EquitySnapshot).where(EquitySnapshot.account_id == ACCOUNT_ID)
        if from_ms is not None:
            query = query.where(EquitySnapshot.time_ms >= from_ms)
        if to_ms is not None:
            query = query.where(EquitySnapshot.time_ms <= to_ms)
        query = query.order_by(EquitySnapshot.time_ms, EquitySnapshot.id)
        async with self.session_factory() as session:
            return list(await session.scalars(query))

    async def trades(
        self, symbol: str | None = None, limit: int = 50, before_id: int | None = None
    ) -> list[Trade]:
        """Newest first; before_id pages to older trades."""
        query = select(Trade).where(Trade.account_id == ACCOUNT_ID)
        if symbol is not None:
            query = query.where(Trade.symbol == symbol)
        if before_id is not None:
            query = query.where(Trade.id < before_id)
        # id, not executed_at: two trades in the same microsecond still keep their order.
        query = query.order_by(Trade.id.desc()).limit(limit)
        async with self.session_factory() as session:
            return list(await session.scalars(query))

    async def trade_stats(self, from_ms: int | None = None, to_ms: int | None = None) -> TradeStats:
        """Totals of the trades executed in the period (both ends inclusive), counted in SQL."""
        period = [Trade.account_id == ACCOUNT_ID]
        if from_ms is not None:
            period.append(Trade.executed_at >= ms_to_datetime(from_ms))
        if to_ms is not None:
            period.append(Trade.executed_at <= ms_to_datetime(to_ms))
        sell = Trade.side == "sell"
        pnl = Trade.realized_pnl.cast(Float)
        totals_query = select(
            func.count(),
            func.count(case((Trade.side == "buy", 1))),
            func.count(case((sell, 1))),
            func.count(case((pnl > 0, 1))),
            func.coalesce(func.sum(_cents(Trade.fee)), 0),
            func.coalesce(func.sum(_cents(Trade.realized_pnl)), 0),
        ).where(*period)
        sells = select(Trade).where(*period, sell).limit(1)
        trade_count = func.count().label("trade_count")
        most_traded_query = (
            select(Trade.symbol, trade_count)
            .where(*period)
            .group_by(Trade.symbol)
            .order_by(trade_count.desc(), Trade.symbol)
            .limit(1)
        )
        async with self.session_factory() as session:
            totals = (await session.execute(totals_query)).one()
            # The earliest trade wins a tie.
            best = await session.scalar(sells.order_by(pnl.desc(), Trade.id))
            worst = await session.scalar(sells.order_by(pnl, Trade.id))
            most_traded = (await session.execute(most_traded_query)).first()
        trades, buys, sell_count, winning, fee_cents, pnl_cents = totals
        return TradeStats(
            trades=trades,
            buys=buys,
            sells=sell_count,
            fees_eur=Decimal(fee_cents).scaleb(-2),
            realized_pnl_eur=Decimal(pnl_cents).scaleb(-2),
            win_rate_percent=_win_rate(winning, sell_count),
            best_sell=_sell_highlight(best),
            worst_sell=_sell_highlight(worst),
            most_traded=(
                None
                if most_traded is None
                else MostTraded(symbol=most_traded.symbol, trades=most_traded.trade_count)
            ),
        )

    # ---------- Internals ----------

    def _starting_balance(self) -> Decimal:
        # Stored to the cent like every other EUR amount: "10000" becomes "10000.00".
        return paper_math.round_eur(self.settings.paper_starting_balance)

    def _require_enabled(self) -> None:
        if not self.settings.paper_trading_enabled:
            raise OrderRejected(403, TRADING_DISABLED)

    def _quote(
        self, request: OrderRequest, account: VirtualAccount, position: Position | None
    ) -> Quote:
        self._require_supported(request.symbol)
        price_source, price = self._execution_price(request.symbol, request.side)
        fill = self._fill_at(request, price, account, position)
        return Quote(request=request, price=price, price_source=price_source, fill=fill)

    def _require_supported(self, symbol: str) -> None:
        if symbol not in self.settings.supported_symbols:
            raise OrderRejected(422, f"Nepodržan par: {symbol}")

    def _fill_at(
        self,
        request: OrderRequest,
        price: Decimal,
        account: VirtualAccount,
        position: Position | None,
    ) -> BuyFill | SellFill:
        """What the order would trade at `price`, checked against the available cash or
        quantity (reservations of open limit orders excluded)."""
        step = self._step(request.symbol)
        min_order = self.settings.paper_min_order_eur
        fill: BuyFill | SellFill

        if request.side == "buy":
            available_cash = account.cash_balance - account.reserved_cash
            if request.amount_eur is not None:
                fill = paper_math.buy_for_amount(
                    request.amount_eur, price, self.fee_rate, step, min_order, available_cash
                )
            elif request.quantity is not None:
                fill = paper_math.buy_quantity(
                    request.quantity, price, self.fee_rate, step, min_order, available_cash
                )
            else:
                raise OrderRejected(422, "Kupovina traži amount_eur ili quantity")
        else:
            if request.quantity is None and not request.all:
                raise OrderRejected(422, "Prodaja traži quantity ili all")
            if position is None:
                raise OrderRejected(
                    400, f"{paper_math.INSUFFICIENT_QUANTITY} – nema pozicije za {request.symbol}"
                )
            fill = paper_math.sell(
                None if request.all else request.quantity,
                price,
                self.fee_rate,
                step,
                min_order,
                available_quantity=position.quantity - position.reserved_quantity,
                position_quantity=position.quantity,
                cost_basis=position.cost_basis,
            )
        return fill

    def _execution_price(self, symbol: str, side: Side) -> tuple[PriceType, Decimal]:
        # Read from memory at execution time, inside the lock; a price the browser saw is
        # never used (SPEC 17.3).
        ticker = self.market_service.ticker(symbol)
        if ticker is None or self.market_service.freshness(symbol) != "live":
            raise OrderRejected(503, f"Podaci za {symbol} nisu sveži – nalog nije izvršen")
        return pick_price(ticker, buying=side == "buy")

    def _step(self, symbol: str) -> Decimal:
        step = None if self.precision_service is None else self.precision_service.step_size(symbol)
        return step or paper_math.DEFAULT_STEP

    async def _apply(
        self,
        session: AsyncSession,
        quote: Quote,
        account: VirtualAccount,
        position: Position | None,
        order_type: OrderType = "market",
        limit_order_id: int | None = None,
    ) -> Trade:
        fill = quote.fill
        symbol = quote.request.symbol
        account.cash_balance += quote.cash_change

        if isinstance(fill, BuyFill):
            if position is None:
                position = Position(
                    account_id=ACCOUNT_ID,
                    symbol=symbol,
                    quantity=fill.quantity,
                    reserved_quantity=Decimal("0"),
                    cost_basis=fill.total,
                )
                session.add(position)
            else:
                position.quantity += fill.quantity
                position.cost_basis += fill.total
        elif position is not None:
            position.quantity -= fill.quantity
            position.cost_basis -= fill.cost_sold
            if position.quantity == 0:
                await session.delete(position)

        trade = Trade(
            account_id=ACCOUNT_ID,
            symbol=symbol,
            side=quote.request.side,
            order_type=order_type,
            limit_order_id=limit_order_id,
            quantity=fill.quantity,
            price=quote.price,
            price_source=quote.price_source,
            notional=fill.notional,
            fee=fill.fee,
            cash_change=quote.cash_change,
            realized_pnl=quote.realized_pnl,
            cash_after=account.cash_balance,
            reason=quote.request.reason,
        )
        session.add(trade)
        # Assigns trade.id and surfaces database errors while the transaction can still roll back.
        await session.flush()
        return trade

    async def _load_account(self, session: AsyncSession) -> VirtualAccount:
        account = await session.get(VirtualAccount, ACCOUNT_ID)
        if account is None:
            account = VirtualAccount(
                id=ACCOUNT_ID,
                starting_balance=self._starting_balance(),
                cash_balance=self._starting_balance(),
                reserved_cash=ZERO_EUR,
                reset_count=0,
            )
            session.add(account)
            await session.flush()
        return account

    async def _load_position(self, session: AsyncSession, symbol: str) -> Position | None:
        return await session.scalar(
            select(Position).where(Position.account_id == ACCOUNT_ID, Position.symbol == symbol)
        )

    async def _load_positions(self, session: AsyncSession) -> list[Position]:
        query = select(Position).where(Position.account_id == ACCOUNT_ID)
        positions = await session.scalars(query)
        # Allowlist order, like the dashboard.
        order = {symbol: index for index, symbol in enumerate(self.settings.supported_symbols)}
        return sorted(positions, key=lambda p: order.get(p.symbol, len(order)))

    def _position_view(self, position: Position) -> PositionView:
        ticker = self.market_service.ticker(position.symbol)
        price_source: PriceType | None = None
        price: Decimal | None = None
        if ticker is not None:
            price_source, price = pick_price(ticker, buying=False)
        value = paper_math.market_value(position.quantity, price)
        unrealized = None if value is None else value - position.cost_basis
        return PositionView(
            symbol=position.symbol,
            quantity=position.quantity,
            reserved_quantity=position.reserved_quantity,
            avg_price=paper_math.average_price(position.cost_basis, position.quantity),
            cost_basis=position.cost_basis,
            stop_loss_price=position.stop_loss_price,
            take_profit_price=position.take_profit_price,
            price=price,
            price_source=price_source,
            market_value=value,
            unrealized_pnl=unrealized,
            unrealized_pnl_percent=paper_math.percent(unrealized, position.cost_basis),
            freshness=self.market_service.freshness(position.symbol),
        )

    async def _account_view(self, session: AsyncSession) -> AccountView:
        account = await self._load_account(session)
        positions = [self._position_view(p) for p in await self._load_positions(session)]
        realized = await session.scalars(
            select(Trade.realized_pnl).where(
                Trade.account_id == ACCOUNT_ID, Trade.realized_pnl.is_not(None)
            )
        )
        positions_value = _sum_or_none(p.market_value for p in positions)
        equity = None if positions_value is None else account.cash_balance + positions_value
        total_pnl = None if equity is None else equity - account.starting_balance
        return AccountView(
            cash_balance=account.cash_balance,
            reserved_cash=account.reserved_cash,
            available_cash=account.cash_balance - account.reserved_cash,
            positions_value=positions_value,
            equity=equity,
            total_pnl=total_pnl,
            total_pnl_percent=paper_math.percent(total_pnl, account.starting_balance),
            realized_pnl=sum((pnl for pnl in realized if pnl is not None), ZERO_EUR),
            unrealized_pnl=_sum_or_none(p.unrealized_pnl for p in positions),
            starting_balance=account.starting_balance,
            reset_at=account.reset_at,
            freshness=paper_math.worst_freshness(p.freshness for p in positions),
            complete=all(p.market_value is not None for p in positions),
            positions=positions,
        )

    async def _add_snapshot(
        self, session: AsyncSession, view: AccountView
    ) -> EquitySnapshot | None:
        # An incomplete equity would show up as a false drop in the chart, so it is skipped.
        if view.equity is None:
            return None
        snapshot = EquitySnapshot(
            account_id=ACCOUNT_ID,
            time_ms=self.clock(),
            equity_eur=view.equity,
            cash_eur=view.cash_balance,
        )
        session.add(snapshot)
        await session.flush()
        return snapshot

    def _remember_positions(self, view: AccountView) -> None:
        """Refreshes the in-memory pairs and exit levels after a committed change."""
        self._held = {p.symbol for p in view.positions}
        self._exits = _exit_map(view.positions)

    async def _broadcast(self, message_type: str, data: BaseModel) -> None:
        # Only after the commit, so a browser never sees a change that was rolled back.
        if self.manager is not None:
            message = {"type": message_type, "data": data.model_dump(mode="json")}
            await self.manager.broadcast(message)


def _side(value: str) -> Side:
    if value == "buy":
        return "buy"
    if value == "sell":
        return "sell"
    raise ValueError(f"Unknown order side: {value!r}")


def _release(order: LimitOrder, account: VirtualAccount, position: Position | None) -> None:
    """Frees what an open limit order holds: its cash (buy) or its quantity (sell)."""
    if order.side == "buy":
        account.reserved_cash -= order.reserved_eur
    elif position is not None:
        position.reserved_quantity -= order.quantity


def _limit_fill(order: LimitOrder, position: Position | None) -> BuyFill | SellFill:
    """The fill with the amounts fixed when the order was placed: reserved = charged."""
    if order.side == "buy":
        return BuyFill(
            quantity=order.quantity,
            notional=order.notional,
            fee=order.fee,
            total=order.reserved_eur,
        )
    # The reserved quantity can never be sold elsewhere, so the position must still hold it.
    if position is None or position.quantity < order.quantity:
        raise RuntimeError(f"Position of {order.symbol} no longer holds limit order {order.id}")
    proceeds = order.notional - order.fee
    cost_sold = paper_math.cost_of_sold(order.quantity, position.quantity, position.cost_basis)
    return SellFill(
        quantity=order.quantity,
        notional=order.notional,
        fee=order.fee,
        proceeds=proceeds,
        cost_sold=cost_sold,
        realized_pnl=proceeds - cost_sold,
    )


def _exit_map(positions: Iterable[Position | PositionView]) -> dict[str, ExitLevels]:
    """symbol -> exit levels, for the positions that have at least one."""
    return {
        p.symbol: ExitLevels(p.stop_loss_price, p.take_profit_price)
        for p in positions
        if p.stop_loss_price is not None or p.take_profit_price is not None
    }


def _sum_or_none(values: Iterable[Decimal | None]) -> Decimal | None:
    """Sum of EUR values; None when any is None (a pair without a price is unknown, not 0)."""
    total = ZERO_EUR
    for value in values:
        if value is None:
            return None
        total += value
    return total


def _cents(
    column: InstrumentedAttribute[Decimal] | InstrumentedAttribute[Decimal | None],
) -> ColumnElement[int]:
    """A stored EUR amount as whole cents, so SQL sums it exactly.

    The amounts are text (DecimalString) and SQLite would sum them as floats; every fee and
    realized result is rounded to the cent (paper_math.round_eur), so cents * 100 as REAL is
    exact well past any virtual balance and rounds back to the same integer.
    """
    return func.round(column.cast(Float) * 100).cast(Integer)


def _win_rate(winning: int, sells: int) -> Decimal | None:
    # Without sells there is no rate at all; 0% would claim every sell lost.
    if sells == 0:
        return None
    return (Decimal(winning * 100) / sells).quantize(WIN_RATE_STEP, rounding=ROUND_HALF_UP)


def _sell_highlight(trade: Trade | None) -> SellHighlight | None:
    if trade is None or trade.realized_pnl is None:
        return None
    return SellHighlight(
        symbol=trade.symbol, realized_pnl=trade.realized_pnl, executed_at=trade.executed_at
    )
