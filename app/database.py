from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

from sqlalchemy import (
    Connection,
    String,
    TypeDecorator,
    event,
    func,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

settings = get_settings()


class Base(DeclarativeBase):
    pass


class DecimalString(TypeDecorator):
    """Stores Decimal as text, because SQLite has no exact decimal type."""

    impl = String(40)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else str(value)

    def process_result_value(self, value, dialect):
        return None if value is None else Decimal(value)


def enable_sqlite_pragmas(engine: AsyncEngine) -> None:
    """Applies the SQLite settings on every new connection (PRAGMAs are per connection)."""
    if engine.dialect.name != "sqlite":
        return
    # An in-memory database has no file for a write-ahead log, so WAL is skipped there.
    in_memory = engine.url.database in (None, "", ":memory:")

    def on_connect(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            if not in_memory:
                # Readers no longer wait for the writer (live candles, alerts) and vice versa.
                cursor.execute("PRAGMA journal_mode=WAL")
            # Safe with WAL: a power loss can drop the last commits, never corrupt the file.
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()

    event.listen(engine.sync_engine, "connect", on_connect)


engine = create_async_engine(settings.database_url)
enable_sqlite_pragmas(engine)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    # Imported here so every model is registered on Base.metadata; a top-level
    # import would be circular, since the models import Base from this module.
    import app.models  # noqa: F401

    database = make_url(settings.database_url).database
    if database and database != ":memory:":
        Path(database).parent.mkdir(parents=True, exist_ok=True)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(add_missing_columns)
        await conn.run_sync(add_missing_indexes)
        await conn.run_sync(backfill_watchlist_positions)


def add_missing_columns(connection: Connection) -> None:
    """Adds model columns that an existing table lacks, since create_all never alters a table.

    Only nullable columns can be added this way (SQLite needs a default for NOT NULL); a
    missing NOT NULL column stops startup instead of failing on the first query.
    """
    inspector = inspect(connection)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            if not column.nullable:
                raise RuntimeError(f"Column {table.name}.{column.name} is missing and NOT NULL")
            column_type = column.type.compile(dialect=connection.dialect)
            connection.execute(
                text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {column_type}')
            )


def add_missing_indexes(connection: Connection) -> None:
    """Creates model indexes that an existing table lacks; create_all only indexes new tables.

    Unlike a missing column this needs no default: SQLite builds the index from the rows
    already there, in one read of the table.
    """
    for table in Base.metadata.sorted_tables:
        for index in table.indexes:
            index.create(connection, checkfirst=True)


def backfill_watchlist_positions(connection: Connection) -> None:
    """Puts watchlist rows without a position after the ordered ones, oldest first.

    Rows from before manual ordering have position NULL; running it again changes nothing.
    """
    # Imported here for the same reason as in init_db: models import Base from this module.
    from app.models import WatchlistItem

    last = connection.scalar(select(func.max(WatchlistItem.position)))
    next_position = 0 if last is None else last + 1
    unordered = connection.scalars(
        select(WatchlistItem.id)
        .where(WatchlistItem.position.is_(None))
        .order_by(WatchlistItem.created_at, WatchlistItem.id)
    ).all()
    for offset, item_id in enumerate(unordered):
        connection.execute(
            update(WatchlistItem)
            .where(WatchlistItem.id == item_id)
            .values(position=next_position + offset)
        )


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
