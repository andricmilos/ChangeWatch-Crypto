from collections.abc import Collection
from typing import TYPE_CHECKING

from fastapi import HTTPException
from fastapi.requests import HTTPConnection

from app.services.background import BackgroundTasks
from app.services.candle_service import CandleService
from app.services.history_service import HistoryService
from app.services.market_data_service import MarketDataService
from app.services.orderbook_service import OrderBookService
from app.services.pair_stats_service import PairStatsService
from app.services.precision_service import PrecisionService
from app.services.runtime_stats import RuntimeStats
from app.websocket.manager import ConnectionManager

if TYPE_CHECKING:
    # Only for the type hints: alert and paper schemas import normalize_symbol from this module.
    from app.services.alert_service import AlertService
    from app.services.paper_trading_service import PaperTradingService


# HTTPConnection (not Request) so the same dependencies work in HTTP and WebSocket routes.
def get_market_service(connection: HTTPConnection) -> MarketDataService:
    # A dependency (not a global) so tests can swap in a fake via app.dependency_overrides.
    return connection.app.state.market_service


def get_orderbook_service(connection: HTTPConnection) -> OrderBookService:
    return connection.app.state.orderbook_service


def get_precision_service(connection: HTTPConnection) -> PrecisionService:
    return connection.app.state.precision_service


def get_pair_stats_service(connection: HTTPConnection) -> PairStatsService:
    return connection.app.state.pair_stats_service


def get_candle_service(connection: HTTPConnection) -> CandleService:
    return connection.app.state.candle_service


def get_history_service(connection: HTTPConnection) -> HistoryService:
    return connection.app.state.history_service


def get_connection_manager(connection: HTTPConnection) -> ConnectionManager:
    return connection.app.state.connection_manager


def get_runtime_stats(connection: HTTPConnection) -> RuntimeStats:
    return connection.app.state.runtime_stats


def get_background_tasks(connection: HTTPConnection) -> BackgroundTasks:
    return connection.app.state.background_tasks


def get_alert_service(connection: HTTPConnection) -> "AlertService":
    return connection.app.state.alert_service


def get_paper_service(connection: HTTPConnection) -> "PaperTradingService":
    return connection.app.state.paper_service


def parse_symbol(raw: str, allowed: Collection[str]) -> str | None:
    """Turn "btceur", "BTC-EUR" or "BTC/EUR" into "BTCEUR"; None for an unknown pair."""
    symbol = raw.strip().upper().replace("-", "").replace("/", "")
    return symbol if symbol in allowed else None


def normalize_symbol(raw: str, allowed: Collection[str]) -> str:
    """parse_symbol for routes: an unknown pair is a 404."""
    symbol = parse_symbol(raw, allowed)
    if symbol is None:
        raise HTTPException(status_code=404, detail=f"Unknown symbol: {raw}")
    return symbol
