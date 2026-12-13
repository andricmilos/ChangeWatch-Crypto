# Every model is imported here so Base.metadata.create_all knows about all tables.
from app.models.alert import PriceAlert
from app.models.candle import Candle
from app.models.note import Note
from app.models.paper import EquitySnapshot, LimitOrder, Position, Trade, VirtualAccount
from app.models.tag import PairNote, PairTag, Tag
from app.models.watchlist import WatchlistItem

__all__ = [
    "Candle",
    "EquitySnapshot",
    "LimitOrder",
    "Note",
    "PairNote",
    "PairTag",
    "Position",
    "PriceAlert",
    "Tag",
    "Trade",
    "VirtualAccount",
    "WatchlistItem",
]
