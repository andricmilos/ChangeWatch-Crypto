"""Virtual trading with made-up EUR at live Binance prices (SPEC 17).

No order ever leaves the server: prices come from MarketDataService's memory and every
change is a row in SQLite.
"""

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models.paper import ACCOUNT_ID, Position, Trade, VirtualAccount
from app.schemas.convert import PriceType
from app.schemas.paper import (
    AccountView,
    MarketOrderResult,
    OrderPreview,
    PaperConfig,
    PositionView,
    Side,
    TradeOut,
)
from app.services import paper_math
from app.services.converter import pick_price
from app.services.market_data_service import MarketDataService
from app.services.paper_math import BuyFill, OrderRejected, SellFill
from app.services.precision_service import PrecisionService
from app.websocket.manager import ConnectionManager

logger = logging.getLogger(__name__)

TRADING_DISABLED = "Virtuelno trgovanje je isključeno na ovom serveru"
ZERO_EUR = Decimal("0.00")


@dataclass(frozen=True)
class OrderRequest:
    """A market order: a buy by amount_eur or quantity, a sell by quantity or all."""

    symbol: str
    side: Side
    amount_eur: Decimal | None = None
    quantity: Decimal | None = None
    all: bool = False


@dataclass(frozen=True)
class Quote:
    request: OrderRequest
    price: Decimal
    price_source: PriceType
    fill: BuyFill | SellFill

    @property
    def cash_change(self) -> Decimal:
        if isinstance(self.fill, BuyFill):
            return -self.fill.total
        return self.fill.proceeds

    @property
    def realized_pnl(self) -> Decimal | None:
        return self.fill.realized_pnl if isinstance(self.fill, SellFill) else None


class PaperTradingService:
    """The one shared virtual account: market orders, positions, history and reset."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        market_service: MarketDataService,
        settings: Settings,
        precision_service: PrecisionService | None = None,
        manager: ConnectionManager | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.market_service = market_service
        self.settings = settings
        self.precision_service = precision_service
        self.manager = manager
        # Every change goes through this lock, so a balance check, the price read and the
        # write can never interleave with another order (one process, SPEC 16.4).
        self._lock = asyncio.Lock()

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
        """Creates the shared account at startup if it does not exist yet."""
        async with self.session_factory() as session, session.begin():
            await self._load_account(session)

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
                result = MarketOrderResult(
                    trade=TradeOut.model_validate(trade),
                    account=await self._account_view(session),
                )
            await self._broadcast("paper_trade", result.trade)
            await self._broadcast("paper_account", result.account)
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
                    await session.execute(delete(Trade).where(Trade.account_id == ACCOUNT_ID))
                    await session.execute(delete(Position).where(Position.account_id == ACCOUNT_ID))
                    # The current setting, so a changed PAPER_STARTING_BALANCE applies here.
                    account.starting_balance = self._starting_balance()
                    account.cash_balance = self._starting_balance()
                    account.reserved_cash = ZERO_EUR
                    account.reset_at = datetime.now(UTC)
                    account.reset_count += 1
                view = await self._account_view(session)
            await self._broadcast("paper_reset", view)
        logger.info("Virtual account reset to %s EUR", view.starting_balance)
        return view

    # ---------- Reads ----------

    async def account(self) -> AccountView:
        async with self.session_factory() as session, session.begin():
            return await self._account_view(session)

    async def positions(self) -> list[PositionView]:
        async with self.session_factory() as session, session.begin():
            return [self._position_view(p) for p in await self._load_positions(session)]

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
        if request.symbol not in self.settings.supported_symbols:
            raise OrderRejected(422, f"Nepodržan par: {request.symbol}")
        price_source, price = self._execution_price(request.symbol, request.side)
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
        return Quote(request=request, price=price, price_source=price_source, fill=fill)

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
            order_type="market",
            quantity=fill.quantity,
            price=quote.price,
            price_source=quote.price_source,
            notional=fill.notional,
            fee=fill.fee,
            cash_change=quote.cash_change,
            realized_pnl=quote.realized_pnl,
            cash_after=account.cash_balance,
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
        )

    async def _broadcast(self, message_type: str, data: BaseModel) -> None:
        # Only after the commit, so a browser never sees a change that was rolled back.
        if self.manager is not None:
            message = {"type": message_type, "data": data.model_dump(mode="json")}
            await self.manager.broadcast(message)


def _sum_or_none(values: Iterable[Decimal | None]) -> Decimal | None:
    """Sum of EUR values; None when any is None (a pair without a price is unknown, not 0)."""
    total = ZERO_EUR
    for value in values:
        if value is None:
            return None
        total += value
    return total
