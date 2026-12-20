from datetime import UTC, datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class WatchlistItem(Base):
    __tablename__ = "watchlist_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    # unique: the database itself rejects duplicates, even when two requests race.
    symbol: Mapped[str] = mapped_column(String(20), unique=True)
    # Manual order, smallest first. Nullable only so add_missing_columns can add it to
    # an existing table; init_db fills it in and the routes always set it.
    position: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
