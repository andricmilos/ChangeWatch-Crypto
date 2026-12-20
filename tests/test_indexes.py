"""The hot queries must keep using an index, so dropping or renaming one fails loudly.

Each statement mirrors the WHERE and ORDER BY of the code named in its id. SQLite's
planner picks indexes from the schema alone (this app never runs ANALYZE), so empty
tables give the same plans as a full database.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Executable, delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Candle,
    EquitySnapshot,
    LimitOrder,
    Note,
    PairTag,
    PriceAlert,
    Tag,
    Trade,
    WatchlistItem,
)
from app.models.paper import ACCOUNT_ID

SYMBOL = "BTCEUR"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
START = NOW - timedelta(days=1)

QUERIES: dict[str, Executable] = {
    # candle_service
    "candles_latest_per_pair": select(Candle)
    .where(Candle.symbol == SYMBOL, Candle.interval == "1m")
    .order_by(Candle.open_time.desc())
    .limit(500),
    "candles_delete_old": delete(Candle).where(Candle.open_time < 1_000),
    # routes_export.export_candles
    "candles_export_range": select(Candle)
    .where(
        Candle.symbol == SYMBOL,
        Candle.interval == "1m",
        Candle.open_time >= 0,
        Candle.open_time <= 1_000,
    )
    .order_by(Candle.open_time),
    # alert_service
    "alerts_load_active": select(PriceAlert).where(PriceAlert.is_active),
    "alerts_list_active": select(PriceAlert)
    .where(PriceAlert.is_active == True)  # noqa: E712  (same SQL as list_alerts builds)
    .order_by(PriceAlert.id.desc()),
    "alerts_list_by_pair": select(PriceAlert)
    .where(PriceAlert.symbol == SYMBOL)
    .order_by(PriceAlert.id.desc()),
    "alerts_triggered_history": select(PriceAlert)
    .where(
        PriceAlert.triggered_at.is_not(None),
        PriceAlert.triggered_at >= START,
        PriceAlert.triggered_at <= NOW,
    )
    .order_by(PriceAlert.triggered_at, PriceAlert.id),
    "alerts_triggered_history_by_pair": select(PriceAlert)
    .where(PriceAlert.triggered_at.is_not(None), PriceAlert.symbol == SYMBOL)
    .order_by(PriceAlert.triggered_at, PriceAlert.id),
    "alerts_recent_triggered": select(PriceAlert)
    .where(PriceAlert.symbol == SYMBOL, PriceAlert.triggered_at.is_not(None))
    .order_by(PriceAlert.triggered_at.desc(), PriceAlert.id.desc())
    .limit(5),
    "alerts_expire_due": update(PriceAlert)
    .where(
        PriceAlert.is_active.is_(True),
        PriceAlert.expires_at.is_not(None),
        PriceAlert.expires_at <= NOW,
    )
    .values(is_active=False),
    "alerts_fire_one": update(PriceAlert)
    .where(
        PriceAlert.id == 1,
        PriceAlert.is_active.is_(True),
        or_(PriceAlert.expires_at.is_(None), PriceAlert.expires_at > NOW),
    )
    .values(is_active=False),
    # routes_notes.list_notes, routes_pairs
    "notes_by_pair_and_time": select(Note)
    .where(Note.symbol == SYMBOL, Note.time_ms >= 0, Note.time_ms <= 1_000)
    .order_by(Note.time_ms, Note.id),
    "notes_count_per_pair": select(func.count()).select_from(Note).where(Note.symbol == SYMBOL),
    # paper_trading_service, routes_export.export_paper_trades
    "trades_history": select(Trade)
    .where(Trade.account_id == ACCOUNT_ID)
    .order_by(Trade.id.desc())
    .limit(50),
    "trades_history_by_pair": select(Trade)
    .where(Trade.account_id == ACCOUNT_ID, Trade.symbol == SYMBOL)
    .order_by(Trade.id.desc())
    .limit(50),
    "trades_by_time": select(Trade)
    .where(Trade.account_id == ACCOUNT_ID, Trade.executed_at >= START, Trade.executed_at <= NOW)
    .order_by(Trade.executed_at, Trade.id),
    "trades_realized_pnl": select(Trade.realized_pnl).where(
        Trade.account_id == ACCOUNT_ID, Trade.realized_pnl.is_not(None)
    ),
    "equity_snapshots_range": select(EquitySnapshot)
    .where(
        EquitySnapshot.account_id == ACCOUNT_ID,
        EquitySnapshot.time_ms >= 0,
        EquitySnapshot.time_ms <= 1_000,
    )
    .order_by(EquitySnapshot.time_ms, EquitySnapshot.id),
    "equity_snapshots_delete_old": delete(EquitySnapshot).where(
        EquitySnapshot.account_id == ACCOUNT_ID, EquitySnapshot.time_ms < 1_000
    ),
    "limit_orders_open": select(LimitOrder)
    .where(LimitOrder.account_id == ACCOUNT_ID, LimitOrder.status == "open")
    .order_by(LimitOrder.id),
    "limit_orders_by_status_and_pair": select(LimitOrder)
    .where(
        LimitOrder.account_id == ACCOUNT_ID,
        LimitOrder.status == "open",
        LimitOrder.symbol == SYMBOL,
    )
    .order_by(LimitOrder.id.desc())
    .limit(50),
    "limit_orders_open_sells_of_pair": select(LimitOrder).where(
        LimitOrder.account_id == ACCOUNT_ID,
        LimitOrder.symbol == SYMBOL,
        LimitOrder.side == "sell",
        LimitOrder.status == "open",
    ),
    # routes_watchlist, pair_meta_service
    "watchlist_delete_by_symbol": delete(WatchlistItem).where(WatchlistItem.symbol == SYMBOL),
    "pair_tags_of_symbols": select(PairTag.symbol, Tag)
    .join(Tag, Tag.id == PairTag.tag_id)
    .where(PairTag.symbol.in_([SYMBOL, "ETHEUR"]))
    .order_by(Tag.name_key, Tag.id),
}


async def query_plan(session: AsyncSession, statement: Executable) -> str:
    sql = statement.compile(session.get_bind(), compile_kwargs={"literal_binds": True})
    rows = await session.execute(text(f"EXPLAIN QUERY PLAN {sql}"))
    # The fourth column is the readable step, e.g. "SEARCH notes USING INDEX ...".
    return "\n".join(row[3] for row in rows)


@pytest.mark.parametrize("name", QUERIES)
async def test_query_uses_an_index(session: AsyncSession, name: str) -> None:
    plan = await query_plan(session, QUERIES[name])

    # "USING INDEX" also matches "USING COVERING INDEX"; a plain primary key lookup
    # ("USING INTEGER PRIMARY KEY") is just as good.
    assert "USING INDEX" in plan or "USING COVERING INDEX" in plan or "PRIMARY KEY" in plan, plan
    # A query that touches several tables must not scan any of them either.
    assert "SCAN" not in plan, plan


@pytest.mark.parametrize(
    ("name", "index"),
    [
        ("candles_delete_old", "ix_candles_open_time"),
        ("alerts_triggered_history", "ix_price_alerts_triggered_at"),
    ],
)
async def test_new_indexes_are_used(session: AsyncSession, name: str, index: str) -> None:
    assert index in await query_plan(session, QUERIES[name])
