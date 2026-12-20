import asyncio
import logging
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import PriceAlert
from app.schemas.alert import AlertCheckOut, AlertCreate, AlertOut, AlertUpdate
from app.schemas.market import MarketTicker
from app.services.market_data_service import MarketDataService, MarketEvent
from app.services.runtime_stats import RuntimeStats
from app.websocket.manager import ConnectionManager

logger = logging.getLogger(__name__)

EXPIRY_INTERVAL_SECONDS = 60.0


class AlertExpiredError(Exception):
    """Turning on an alert whose deadline has passed; it needs a new deadline or none."""


def is_condition_met(condition: str, price: Decimal, target: Decimal) -> bool:
    if condition == "above":
        return price >= target
    if condition == "below":
        return price <= target
    raise ValueError(f"Unknown alert condition: {condition!r}")


class AlertService:
    """Price alerts: stored in SQLite, checked in memory on every fresh ticker."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        market_service: MarketDataService,
        manager: ConnectionManager,
        stats: RuntimeStats | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.stats = stats or RuntimeStats()
        self.market_service = market_service
        self.manager = manager
        # symbol -> active alerts; kept in memory so a tick never has to read the database.
        self._active: dict[str, list[PriceAlert]] = {}

    async def load_active(self) -> None:
        async with self.session_factory() as session:
            alerts = (await session.scalars(select(PriceAlert).where(PriceAlert.is_active))).all()
        grouped: dict[str, list[PriceAlert]] = defaultdict(list)
        for alert in alerts:
            grouped[alert.symbol].append(alert)
        self._active = dict(grouped)

    def active_alerts(self, symbol: str) -> list[PriceAlert]:
        return list(self._active.get(symbol, []))

    def active_count(self) -> int:
        return sum(len(alerts) for alerts in self._active.values())

    async def list_alerts(
        self, active: bool | None = None, symbol: str | None = None
    ) -> list[PriceAlert]:
        query = select(PriceAlert).order_by(PriceAlert.id.desc())
        if active is not None:
            query = query.where(PriceAlert.is_active == active)
        if symbol is not None:
            query = query.where(PriceAlert.symbol == symbol)
        async with self.session_factory() as session:
            return list(await session.scalars(query))

    async def list_triggered(
        self,
        symbol: str | None,
        start: datetime | None,
        end: datetime | None,
        active: bool | None = None,
    ) -> list[PriceAlert]:
        """Fired alerts with start <= triggered_at <= end, oldest first."""
        query = select(PriceAlert).where(PriceAlert.triggered_at.is_not(None))
        if symbol is not None:
            query = query.where(PriceAlert.symbol == symbol)
        if start is not None:
            query = query.where(PriceAlert.triggered_at >= start)
        if end is not None:
            query = query.where(PriceAlert.triggered_at <= end)
        if active is not None:
            query = query.where(PriceAlert.is_active == active)
        # id breaks ties, so alerts fired by the same tick keep the order they were made in.
        query = query.order_by(PriceAlert.triggered_at, PriceAlert.id)
        async with self.session_factory() as session:
            return list(await session.scalars(query))

    async def recent_triggered(self, symbol: str, limit: int) -> list[PriceAlert]:
        """The pair's last `limit` fired alerts, newest first."""
        query = (
            select(PriceAlert)
            .where(PriceAlert.symbol == symbol, PriceAlert.triggered_at.is_not(None))
            .order_by(PriceAlert.triggered_at.desc(), PriceAlert.id.desc())
            .limit(limit)
        )
        async with self.session_factory() as session:
            return list(await session.scalars(query))

    async def create(self, payload: AlertCreate) -> PriceAlert:
        alert = PriceAlert(
            symbol=payload.symbol,
            target_price=payload.target_price,
            condition=payload.condition,
            expires_at=payload.expires_at,
        )
        async with self.session_factory() as session:
            session.add(alert)
            await session.commit()
        await self.load_active()
        return alert

    def check(self, payload: AlertCreate) -> AlertCheckOut:
        """Whether an alert like this would fire right away; nothing is stored."""
        ticker = self.market_service.ticker(payload.symbol)
        freshness = self.market_service.freshness(payload.symbol)
        price = None if ticker is None else ticker.last_price
        # Same rule as handle_event: only a live price can say the alert would fire.
        already_met = (
            is_condition_met(payload.condition, price, payload.target_price)
            if price is not None and freshness == "live"
            else None
        )
        return AlertCheckOut(already_met=already_met, current_price=price, freshness=freshness)

    async def get(self, alert_id: int) -> PriceAlert | None:
        async with self.session_factory() as session:
            return await session.get(PriceAlert, alert_id)

    async def update(self, alert_id: int, payload: AlertUpdate) -> PriceAlert | None:
        async with self.session_factory() as session:
            alert = await session.get(PriceAlert, alert_id)
            if alert is None:
                return None
            if payload.target_price is not None:
                alert.target_price = payload.target_price
            # fields_set tells "expires_at": null (remove the deadline) from a missing field.
            if "expires_at" in payload.model_fields_set:
                alert.expires_at = payload.expires_at
            if payload.is_active and alert.is_expired():
                raise AlertExpiredError(alert_id)
            if payload.is_active is not None:
                if payload.is_active and not alert.is_active:
                    # Re-enabling starts over: the alert can fire again exactly once.
                    alert.triggered_at = None
                    alert.triggered_price = None
                alert.is_active = payload.is_active
            await session.commit()
        await self.load_active()
        return alert

    async def delete(self, alert_id: int) -> bool:
        async with self.session_factory() as session:
            alert = await session.get(PriceAlert, alert_id)
            if alert is None:
                return False
            await session.delete(alert)
            await session.commit()
        await self.load_active()
        return True

    async def handle_event(self, event: MarketEvent) -> None:
        """MarketDataService subscriber: check alerts against every fresh ticker price."""
        if event["type"] != "ticker":
            return
        ticker: MarketTicker = event["data"]
        # A stale price (or none at all) must never fire an alert.
        if self.market_service.freshness(ticker.symbol) != "live":
            return
        now = datetime.now(UTC)
        for alert in self.active_alerts(ticker.symbol):
            # The expiry task may not have run yet; an expired alert must still never fire.
            if alert.is_expired(now):
                continue
            if is_condition_met(alert.condition, ticker.last_price, alert.target_price):
                await self._trigger(alert, ticker.last_price)

    async def _trigger(self, alert: PriceAlert, price: Decimal) -> None:
        # Out of memory first, so the next tick does not try this alert again.
        alerts = self._active.get(alert.symbol, [])
        if alert not in alerts:
            return
        alerts.remove(alert)

        # The database decides who fires it: only one UPDATE can see is_active = true, and
        # the deadline check here keeps a concurrent PATCH from sneaking past is_expired().
        now = datetime.now(UTC)
        statement = (
            update(PriceAlert)
            .where(
                PriceAlert.id == alert.id,
                PriceAlert.is_active.is_(True),
                or_(PriceAlert.expires_at.is_(None), PriceAlert.expires_at > now),
            )
            .values(is_active=False, triggered_at=now, triggered_price=price)
        )
        try:
            async with self.session_factory() as session:
                # DML statements return a CursorResult; execute() is typed as the generic Result.
                result = cast(CursorResult[Any], await session.execute(statement))
                await session.commit()
                if result.rowcount == 0:
                    return
                triggered = await session.get(PriceAlert, alert.id, populate_existing=True)
        except SQLAlchemyError as exc:
            self.stats.record_db_write_error()
            logger.error("Failed to store fired alert %s (%s): %r", alert.id, alert.symbol, exc)
            raise

        self.stats.record_alert_triggered()
        logger.info(
            "Alert %s fired: %s %s %s at %s (%d still active)",
            alert.id,
            alert.symbol,
            alert.condition,
            alert.target_price,
            price,
            self.active_count(),
        )
        data = AlertOut.model_validate(triggered).model_dump(mode="json")
        await self.manager.broadcast({"type": "alert_triggered", "data": data})

    async def expire_due(self) -> list[PriceAlert]:
        """Turns off every active alert whose deadline has passed, in a single UPDATE."""
        statement = (
            update(PriceAlert)
            .where(
                PriceAlert.is_active.is_(True),
                PriceAlert.expires_at.is_not(None),
                PriceAlert.expires_at <= datetime.now(UTC),
            )
            .values(is_active=False)
            .returning(PriceAlert)
        )
        try:
            async with self.session_factory() as session:
                expired = list(await session.scalars(statement))
                await session.commit()
        except SQLAlchemyError:
            self.stats.record_db_write_error()
            raise
        if not expired:
            return []

        expired_ids = {alert.id for alert in expired}
        self._active = {
            symbol: remaining
            for symbol, alerts in self._active.items()
            if (remaining := [alert for alert in alerts if alert.id not in expired_ids])
        }
        for alert in expired:
            logger.info(
                "Alert %s expired: %s %s %s",
                alert.id,
                alert.symbol,
                alert.condition,
                alert.target_price,
            )
            data = AlertOut.model_validate(alert).model_dump(mode="json")
            await self.manager.broadcast({"type": "alert_expired", "data": data})
        return expired

    async def run_expiry(self, interval_seconds: float = EXPIRY_INTERVAL_SECONDS) -> None:
        """Background task: expire due alerts now and then every `interval_seconds`."""
        while True:
            # Any failure is logged and retried on the next run; the app keeps running.
            try:
                await self.expire_due()
            except Exception:
                logger.exception("Failed to expire due alerts")
            await asyncio.sleep(interval_seconds)
