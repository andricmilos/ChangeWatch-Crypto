from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
)

from app.api.dependencies import normalize_symbol
from app.config import get_settings
from app.schemas.market import FRESHNESS_DESCRIPTION
from app.schemas.tag import UtcDatetime
from app.services.exchange_client import to_display_symbol

AlertCondition = Literal["above", "below"]
AlertStatus = Literal["active", "disabled", "triggered", "expired"]
Freshness = Literal["live", "stale", "no_data"]
# allow_inf_nan is off by default for Decimal, so "NaN" and "Infinity" are rejected too.
TargetPrice = Annotated[
    Decimal,
    Field(
        gt=0,
        decimal_places=8,
        description="Target price in EUR; greater than 0, at most 8 decimals.",
        examples=["75000.00"],
    ),
]

MAX_ALERT_LIFETIME = timedelta(days=365)


def check_expires_at(value: datetime) -> datetime:
    value = value.astimezone(UTC)
    now = datetime.now(UTC)
    if value <= now:
        raise ValueError("expires_at must be in the future")
    if value > now + MAX_ALERT_LIFETIME:
        raise ValueError("expires_at must be at most 1 year ahead")
    return value


# AwareDatetime: a time without a zone would be read differently by browser and server.
ExpiresAt = Annotated[
    AwareDatetime,
    AfterValidator(check_expires_at),
    Field(
        description=(
            "When the alert stops being able to fire, with a time zone; in the future and at "
            "most 1 year ahead. Stored in UTC."
        ),
        examples=["2026-12-31T23:00:00Z"],
    ),
]

CONDITION_DESCRIPTION = "above: fires when price >= target; below: fires when price <= target."


class AlertCreate(BaseModel):
    symbol: str = Field(
        description="Supported pair; btceur, BTC-EUR and BTC/EUR are accepted too.",
        examples=["BTCEUR"],
    )
    target_price: TargetPrice
    condition: AlertCondition = Field(description=CONDITION_DESCRIPTION, examples=["above"])
    expires_at: ExpiresAt | None = None

    @field_validator("symbol")
    @classmethod
    def symbol_in_allowlist(cls, value: str) -> str:
        # normalize_symbol raises a 404 meant for paths; in a request body it must be a 422.
        try:
            return normalize_symbol(value, get_settings().supported_symbols)
        except HTTPException as exc:
            raise ValueError(f"Unsupported symbol: {value}") from exc


class AlertCheckOut(BaseModel):
    already_met: bool | None = Field(
        description=(
            "Whether the live price already meets the condition, so the alert would fire on the "
            "next tick; null without a fresh price."
        ),
        examples=[True],
    )
    current_price: Decimal | None = Field(
        description="Latest price in EUR, even if stale; null before the first ticker.",
        examples=["70120.00"],
    )
    freshness: Freshness = Field(description=FRESHNESS_DESCRIPTION, examples=["live"])


class AlertUpdate(BaseModel):
    """Only the fields sent are changed; "expires_at": null removes the deadline."""

    is_active: bool | None = Field(
        default=None,
        description=(
            "Turn the alert on or off; turning it on again clears triggered_at. An alert whose "
            "deadline has passed can only be turned on with a new expires_at or with null."
        ),
        examples=[True],
    )
    target_price: TargetPrice | None = None
    expires_at: ExpiresAt | None = None


class AlertOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int = Field(description="Alert id.", examples=[7])
    symbol: str = Field(description="Pair in Binance format.", examples=["BTCEUR"])
    target_price: Decimal = Field(description="Target price in EUR.", examples=["75000.00"])
    condition: AlertCondition = Field(description=CONDITION_DESCRIPTION, examples=["above"])
    is_active: bool = Field(
        description="False once the alert fired or was turned off.", examples=[True]
    )
    created_at: datetime = Field(
        description="When the alert was created.", examples=["2026-10-21T14:05:12Z"]
    )
    triggered_at: datetime | None = Field(
        description="When the alert fired; null if it has not.", examples=[None]
    )
    triggered_price: Decimal | None = Field(
        description="Price that fired the alert; null if it has not.", examples=[None]
    )
    expires_at: UtcDatetime | None = Field(
        description="When the alert expires (UTC); null if it never does.",
        examples=["2026-12-31T23:00:00Z"],
    )
    status: AlertStatus = Field(
        description=(
            "Derived: triggered once it fired (even past its deadline), expired once "
            "expires_at has passed, otherwise active or disabled."
        ),
        examples=["active"],
    )

    # mypy rejects decorators above @property; Pydantic documents this ignore as the fix.
    @computed_field(description="Pair for display.", examples=["BTC/EUR"])  # type: ignore[prop-decorator]
    @property
    def display_symbol(self) -> str:
        return to_display_symbol(self.symbol)
