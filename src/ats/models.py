"""Shared domain types. Money, prices and sizes are Decimal, never float."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


class AssetClass(StrEnum):
    FOREX = "forex"
    CRYPTO = "crypto"
    INDEX = "index"
    GOLD = "gold"


class ContractKind(StrEnum):
    SPOT = "spot"
    CFD = "cfd"
    FUTURE = "future"
    PERPETUAL = "perpetual"


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1


class Timeframe(StrEnum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    M30 = "30m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"
    W1 = "1w"
    MN1 = "1M"


FIXED_DURATIONS: dict[Timeframe, timedelta] = {
    Timeframe.M1: timedelta(minutes=1),
    Timeframe.M5: timedelta(minutes=5),
    Timeframe.M15: timedelta(minutes=15),
    Timeframe.M30: timedelta(minutes=30),
    Timeframe.H1: timedelta(hours=1),
    Timeframe.H4: timedelta(hours=4),
    Timeframe.D1: timedelta(days=1),
    Timeframe.W1: timedelta(weeks=1),
}


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value


AwareDatetime = Annotated[datetime, AfterValidator(_require_aware)]
Positive = Annotated[Decimal, Field(gt=0)]
NonNegative = Annotated[Decimal, Field(ge=0)]


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Instrument(Frozen):
    """Contract terms for one symbol on one venue, as reported by that venue.

    The same name on two venues is two instruments: XAUUSD can be 100 oz per lot
    at one broker and 1 oz at another, so terms are never defaulted.
    """

    venue: str
    symbol: str
    asset_class: AssetClass
    kind: ContractKind
    quote_currency: str
    contract_size: Positive
    tick_size: Positive
    size_step: Positive
    min_size: Positive
    max_size: Positive | None = None
    correlation_group: str | None = None

    @property
    def key(self) -> str:
        return f"{self.venue}:{self.symbol}"


class Candle(Frozen):
    open_time: AwareDatetime
    close_time: AwareDatetime
    open: Positive
    high: Positive
    low: Positive
    close: Positive
    volume: NonNegative = Decimal(0)

    @property
    def timeframe(self) -> Timeframe:
        size = self.close_time - self.open_time
        for timeframe, duration in FIXED_DURATIONS.items():
            if duration == size:
                return timeframe
        raise ValueError(f"{size} is not a supported candle length")

    @model_validator(mode="after")
    def _consistent(self) -> Candle:
        if self.close_time <= self.open_time:
            raise ValueError("candle must close after it opens")
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError("candle high/low do not contain open/close")
        return self


class TradeSetup(Frozen):
    """What a strategy proposes. It has no size: only the risk engine sets size."""

    instrument_key: str
    side: Side
    entry: Positive
    stop_loss: Positive
    take_profit: Positive
    created_at: AwareDatetime
    strategy_id: str
    strategy_version: str
    strategy_hash: str
    passed_rules: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _levels_make_sense(self) -> TradeSetup:
        s = self.side.sign
        if (self.entry - self.stop_loss) * s <= 0:
            raise ValueError("stop-loss is on the wrong side of entry")
        if (self.take_profit - self.entry) * s <= 0:
            raise ValueError("take-profit is on the wrong side of entry")
        return self

    @property
    def reward_to_risk(self) -> Decimal:
        return abs(self.take_profit - self.entry) / abs(self.entry - self.stop_loss)
