"""Virtual trading with made-up EUR (SPEC 17.11); nothing here ever reaches the exchange."""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, DecimalString

# There is one shared account; every table still has account_id, so more accounts later
# need no data migration.
ACCOUNT_ID = 1


def utc_now() -> datetime:
    return datetime.now(UTC)


class VirtualAccount(Base):
    __tablename__ = "paper_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    starting_balance: Mapped[Decimal] = mapped_column(DecimalString)
    cash_balance: Mapped[Decimal] = mapped_column(DecimalString)
    # Held for open buy limit orders; available cash is cash_balance - reserved_cash.
    reserved_cash: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("0"))
    reset_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class Position(Base):
    __tablename__ = "paper_positions"
    __table_args__ = (UniqueConstraint("account_id", "symbol"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"))
    symbol: Mapped[str] = mapped_column(String(20))
    quantity: Mapped[Decimal] = mapped_column(DecimalString)
    # Held for open sell limit orders; available quantity is quantity - reserved_quantity.
    reserved_quantity: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("0"))
    # Total EUR paid for the quantity, buy fees included; the average price is derived from it.
    cost_basis: Mapped[Decimal] = mapped_column(DecimalString)
    # Exit levels (SPEC 17.9a): sell everything when the bid falls to stop_loss_price or rises
    # to take_profit_price. They live on the row, so a new position never inherits old ones.
    stop_loss_price: Mapped[Decimal | None] = mapped_column(DecimalString, default=None)
    take_profit_price: Mapped[Decimal | None] = mapped_column(DecimalString, default=None)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now
    )


class Trade(Base):
    __tablename__ = "paper_trades"
    # The history is read newest first, per account.
    __table_args__ = (Index("ix_paper_trades_account_executed", "account_id", "executed_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"))
    symbol: Mapped[str] = mapped_column(String(20))
    side: Mapped[str] = mapped_column(String(4))  # "buy" or "sell"
    # "market", "limit", "stop_loss" or "take_profit"
    order_type: Mapped[str] = mapped_column(String(11))
    # Set by limit order fills (SPEC 17.9). No foreign key: a reset deletes the trades but
    # keeps the limit orders as history.
    limit_order_id: Mapped[int | None] = mapped_column(Integer, default=None)
    quantity: Mapped[Decimal] = mapped_column(DecimalString)
    price: Mapped[Decimal] = mapped_column(DecimalString)
    price_source: Mapped[str] = mapped_column(String(5))  # "ask", "bid", "last" or "limit"
    notional: Mapped[Decimal] = mapped_column(DecimalString)
    fee: Mapped[Decimal] = mapped_column(DecimalString)
    # Negative for a buy, positive for a sell.
    cash_change: Mapped[Decimal] = mapped_column(DecimalString)
    # Only for a sell: proceeds minus the cost basis of the sold quantity.
    realized_pnl: Mapped[Decimal | None] = mapped_column(DecimalString, default=None)
    cash_after: Mapped[Decimal] = mapped_column(DecimalString)
    # Why the trade was made, in the user's words; None when empty. Unlike every other
    # field it can be changed later.
    reason: Mapped[str | None] = mapped_column(String(200), default=None)
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class EquitySnapshot(Base):
    """The account's value at one moment, for the equity chart (SPEC 17.8)."""

    __tablename__ = "paper_equity_snapshots"
    # The chart reads a time range per account, oldest first.
    __table_args__ = (Index("ix_paper_equity_snapshots_account_time", "account_id", "time_ms"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"))
    # UTC milliseconds, like the chart's time axis.
    time_ms: Mapped[int] = mapped_column(BigInteger)
    equity_eur: Mapped[Decimal] = mapped_column(DecimalString)
    cash_eur: Mapped[Decimal] = mapped_column(DecimalString)


class LimitOrder(Base):
    """A buy or sell waiting for its price (SPEC 17.9); its money or quantity stays reserved."""

    __tablename__ = "paper_limit_orders"
    # Open orders are loaded per status at startup and listed per pair.
    __table_args__ = (Index("ix_paper_limit_orders_status_symbol", "status", "symbol"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"))
    symbol: Mapped[str] = mapped_column(String(20))
    side: Mapped[str] = mapped_column(String(4))  # "buy" or "sell"
    limit_price: Mapped[Decimal] = mapped_column(DecimalString)
    quantity: Mapped[Decimal] = mapped_column(DecimalString)
    # Worked out when the order is placed and charged exactly so when it fills.
    notional: Mapped[Decimal] = mapped_column(DecimalString)
    fee: Mapped[Decimal] = mapped_column(DecimalString)
    # A buy's notional + fee, held in VirtualAccount.reserved_cash; 0 for a sell, whose
    # quantity is held in Position.reserved_quantity instead.
    reserved_eur: Mapped[Decimal] = mapped_column(DecimalString)
    status: Mapped[str] = mapped_column(String(9), default="open")  # open, filled, cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    trade_id: Mapped[int | None] = mapped_column(Integer, default=None)
    # Moves to the trade when the order fills; None when empty.
    reason: Mapped[str | None] = mapped_column(String(200), default=None)
