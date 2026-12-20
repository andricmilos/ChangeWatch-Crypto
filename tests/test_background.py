import asyncio
import logging
import time
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.main as main
from app.config import Settings
from app.database import Base
from app.services.background import BackgroundTasks
from app.services.exchange_client import BinanceRestClient
from app.services.market_data_service import MarketDataService


async def forever() -> None:
    await asyncio.Event().wait()


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_failed_task_logs_error_with_its_name(caplog):
    async def broken() -> None:
        raise RuntimeError("boom")

    background = BackgroundTasks()
    with caplog.at_level(logging.ERROR, logger="app.services.background"):
        background.start("broken_job", broken())
        await settle()

    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert "broken_job" in record.getMessage()
    assert isinstance(record.exc_info[1], RuntimeError)
    assert background.snapshot() == [{"name": "broken_job", "running": False}]


async def test_cancelled_task_is_not_logged_as_failed(caplog):
    background = BackgroundTasks()
    background.start("job", forever())
    await settle()

    with caplog.at_level(logging.ERROR, logger="app.services.background"):
        await background.stop_all()

    assert caplog.records == []


async def test_snapshot_lists_running_tasks_in_start_order():
    background = BackgroundTasks()
    background.start("first", forever())
    background.start("second", forever())

    assert background.snapshot() == [
        {"name": "first", "running": True},
        {"name": "second", "running": True},
    ]
    await background.stop_all()


async def test_name_of_a_running_task_cannot_be_reused():
    background = BackgroundTasks()
    background.start("job", forever())
    duplicate = forever()

    with pytest.raises(ValueError, match="job"):
        background.start("job", duplicate)

    assert duplicate.cr_frame is None  # closed, so no "never awaited" warning
    await background.stop_all()


async def test_stop_all_cancels_every_task():
    background = BackgroundTasks()
    tasks = [background.start(name, forever()) for name in ("a", "b", "c")]
    await settle()

    await background.stop_all()

    assert all(task.cancelled() for task in tasks)
    assert background.snapshot() == []


async def test_task_ignoring_cancellation_does_not_block_shutdown(caplog):
    release = asyncio.Event()

    async def stubborn() -> None:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    background = BackgroundTasks()
    stuck = background.start("stubborn_job", stubborn())
    polite = background.start("polite_job", forever())
    await settle()

    started = time.monotonic()
    with caplog.at_level(logging.ERROR, logger="app.services.background"):
        await background.stop_all(timeout=0.1)
    elapsed = time.monotonic() - started

    assert elapsed < 1
    assert polite.cancelled()
    assert not stuck.done()
    assert [r.getMessage() for r in caplog.records] == [
        "Background task stubborn_job did not stop within 0.1 s"
    ]
    release.set()
    await stuck


# ---------- Lifespan ----------


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_no_task_is_left_after_the_app_shuts_down(monkeypatch, session_factory):
    async def noop() -> None:
        return None

    async def start_without_stream(self: MarketDataService) -> None:
        self.events.start()

    async def never_answers(self: BinanceRestClient, symbols: list[str]) -> None:
        await forever()

    # No Binance connection and no real database; everything else runs for real.
    monkeypatch.setattr(main, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(main, "init_db", noop)
    monkeypatch.setattr(main, "SessionLocal", session_factory)
    monkeypatch.setattr(MarketDataService, "start", start_without_stream)
    monkeypatch.setattr(BinanceRestClient, "get_exchange_info", never_answers)
    monkeypatch.setattr(BinanceRestClient, "get_tickers", never_answers)
    before = asyncio.all_tasks()
    test_app = FastAPI()

    async with main.lifespan(test_app):
        await settle()
        assert test_app.state.background_tasks.snapshot() == [
            {"name": name, "running": True}
            for name in (
                "candle_cleanup",
                "rest_fallback",
                "alert_expiry",
                "paper_snapshots",
                "paper_valuation",
                "precision",
            )
        ]

    assert asyncio.all_tasks() == before
