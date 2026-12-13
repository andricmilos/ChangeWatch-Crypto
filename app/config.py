import re
from decimal import Decimal
from functools import lru_cache
from typing import Any

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "INFO"
    database_url: str = "sqlite+aiosqlite:///./data/changewatch.db"
    supported_symbols: list[str] = ["BTCEUR", "ETHEUR", "SOLEUR", "BNBEUR", "ADAEUR"]
    binance_ws_url: str = "wss://data-stream.binance.vision"
    binance_rest_url: str = "https://data-api.binance.vision"
    stale_after_seconds: int = 15
    reconnect_initial_delay: float = 1.0
    reconnect_max_delay: float = 60.0
    kline_intervals: list[str] = ["1m", "5m", "15m", "1h"]
    receive_timeout_seconds: int = 30
    rolling_windows: list[str] = ["1h", "4h"]
    # While the stream has been down this long, prices are polled from REST at this interval.
    rest_fallback_after_seconds: int = 30
    rest_fallback_interval_seconds: int = 10
    # Spread (in % of the mid price) above which a market is flagged as less liquid.
    spread_warning_percent: Decimal = Decimal("0.5")
    # Stored 1m candles older than this are deleted by the periodic cleanup.
    candle_retention_days: int = 30
    # False makes chart notes read-only, e.g. for a public demo where anyone could edit them.
    notes_write_enabled: bool = True
    # Top bids and asks per pair from the <symbol>@depth<levels> stream (1000 ms updates).
    orderbook_enabled: bool = True
    orderbook_levels: int = 10
    # A pair's order book older than this is shown as stale; Binance sends one every second.
    orderbook_stale_seconds: int = 5
    # Per-subscriber queue sizes (see EventBus). "latest" holds one event per pair and kind,
    # so it rarely fills; "keep_all" must absorb a burst while the database is slow.
    event_queue_size_latest: int = 100
    event_queue_size_keep_all: int = 1000
    # Virtual trading with made-up EUR (SPEC 17); nothing is ever sent to the exchange.
    # False makes every paper change a 403 while the read routes keep working.
    paper_trading_enabled: bool = True
    paper_starting_balance: Decimal = Decimal("10000")
    # Approximate fee in percent; the real Binance fee depends on account tier and BNB discount.
    paper_fee_percent: Decimal = Decimal("0.1")
    paper_min_order_eur: Decimal = Decimal("10")

    @field_validator("supported_symbols")
    @classmethod
    def normalize_symbols(cls, symbols: list[str]) -> list[str]:
        normalized = [symbol.strip().upper() for symbol in symbols]
        if not normalized:
            raise ValueError("supported_symbols must not be empty")
        return normalized

    @field_validator("rolling_windows")
    @classmethod
    def check_rolling_windows(cls, windows: list[str]) -> list[str]:
        # Each window needs its own MarketView field, so only these two are supported.
        unknown = [window for window in windows if window not in ("1h", "4h")]
        if unknown:
            raise ValueError(f"Unsupported rolling windows {unknown}; use 1h and/or 4h")
        return windows

    @field_validator("rest_fallback_after_seconds", "rest_fallback_interval_seconds")
    @classmethod
    def check_rest_fallback_seconds(cls, seconds: int) -> int:
        # 0 would poll Binance in a tight loop and quickly hit its rate limit.
        if seconds <= 0:
            raise ValueError("REST fallback seconds must be greater than 0")
        return seconds

    @field_validator("candle_retention_days")
    @classmethod
    def check_candle_retention_days(cls, days: int) -> int:
        if days <= 0:
            raise ValueError("candle_retention_days must be greater than 0")
        return days

    @field_validator("orderbook_levels")
    @classmethod
    def check_orderbook_levels(cls, levels: int) -> int:
        # Binance only offers these partial book depths.
        if levels not in (5, 10, 20):
            raise ValueError("orderbook_levels must be 5, 10 or 20")
        return levels

    @field_validator("orderbook_stale_seconds")
    @classmethod
    def check_orderbook_stale_seconds(cls, seconds: int) -> int:
        if seconds <= 0:
            raise ValueError("orderbook_stale_seconds must be greater than 0")
        return seconds

    @field_validator("event_queue_size_latest", "event_queue_size_keep_all")
    @classmethod
    def check_event_queue_size(cls, size: int) -> int:
        # asyncio.Queue treats 0 as unbounded, which would remove the backpressure.
        if size <= 0:
            raise ValueError("event queue sizes must be greater than 0")
        return size

    @field_validator("paper_starting_balance")
    @classmethod
    def check_paper_starting_balance(cls, value: Decimal) -> Decimal:
        _check_decimal_places(value, 2, "paper_starting_balance")
        if not Decimal("0") < value <= MAX_PAPER_STARTING_BALANCE:
            raise ValueError("paper_starting_balance must be greater than 0 and at most 1000000000")
        return value

    @field_validator("paper_fee_percent")
    @classmethod
    def check_paper_fee_percent(cls, value: Decimal) -> Decimal:
        _check_decimal_places(value, 4, "paper_fee_percent")
        if not Decimal("0") <= value <= MAX_PAPER_FEE_PERCENT:
            raise ValueError("paper_fee_percent must be between 0 and 5")
        return value

    @field_validator("paper_min_order_eur")
    @classmethod
    def check_paper_min_order_eur(cls, value: Decimal) -> Decimal:
        _check_decimal_places(value, 2, "paper_min_order_eur")
        if value <= 0:
            raise ValueError("paper_min_order_eur must be greater than 0")
        return value

    @model_validator(mode="after")
    def check_paper_min_below_starting_balance(self) -> "Settings":
        if self.paper_min_order_eur >= self.paper_starting_balance:
            raise ValueError("paper_min_order_eur must be less than paper_starting_balance")
        return self


MAX_PAPER_STARTING_BALANCE = Decimal("1000000000")
MAX_PAPER_FEE_PERCENT = Decimal("5")


def _check_decimal_places(value: Decimal, places: int, name: str) -> None:
    # Also rejects NaN and Infinity, whose exponent is not an int.
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or -exponent > places:
        raise ValueError(f"{name} must be a finite number with at most {places} decimals")


SECRET_FIELD_PATTERN = re.compile(r"secret|token|password|key", re.IGNORECASE)
# The password in "scheme://user:password@host", in any setting that holds a URL.
URL_PASSWORD_PATTERN = re.compile(r"(://[^:/@\s]+:)[^@/\s]+@")
MASK = "***"


def _redact(name: str, value: Any) -> Any:
    if SECRET_FIELD_PATTERN.search(name):
        return MASK
    if isinstance(value, str):
        return URL_PASSWORD_PATTERN.sub(rf"\g<1>{MASK}@", value)
    if isinstance(value, list):
        return [_redact("", item) for item in value]
    return value


def settings_summary(settings: Settings, version: str | None = None) -> str:
    # Built from model_dump, so a newly added setting shows up without touching this code.
    title = f"ChangeWatch Crypto {version}" if version else "ChangeWatch Crypto"
    lines = [f"Starting {title} with settings:"]
    for name, value in settings.model_dump(mode="json").items():
        lines.append(f"  {name.upper()} = {_redact(name, value)}")
    return "\n".join(lines)


@lru_cache
def get_settings() -> Settings:
    return Settings()
