from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, DecimalString


class PriceAlert(Base):
    __tablename__ = "price_alerts"
    # The fired-alert history is read by time range, oldest first, often without a pair.
    __table_args__ = (Index("ix_price_alerts_triggered_at", "triggered_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(20), index=True)
    target_price: Mapped[Decimal] = mapped_column(DecimalString)
    # "above" (price >= target) or "below" (price <= target).
    condition: Mapped[str] = mapped_column(String(5))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    triggered_price: Mapped[Decimal | None] = mapped_column(DecimalString, default=None)
    # After this moment the alert can no longer fire; null means it never expires.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        # SQLite gives stored (UTC) times back without a zone.
        expires_at = self.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return expires_at <= (now or datetime.now(UTC))

    @property
    def status(self) -> str:
        """Derived, not stored, so it can never disagree with the columns it comes from."""
        # A fired alert stays "triggered" even after its deadline passes.
        if self.triggered_at is not None:
            return "triggered"
        if self.is_expired():
            return "expired"
        return "active" if self.is_active else "disabled"
