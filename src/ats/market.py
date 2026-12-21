"""Load saved candles and a market's contract terms and costs from files."""

from __future__ import annotations

import csv
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import Field

from ats.models import Candle, Frozen, Instrument, Positive
from ats.paper import Overnight
from ats.risk import Costs


class OvernightTerms(Frozen):
    long: Decimal = Decimal(0)
    short: Decimal = Decimal(0)
    rollover_utc: time = time(22, 0)

    def terms(self) -> Overnight:
        return Overnight(self.long, self.short, self.rollover_utc)


class Market(Frozen):
    instrument: Instrument
    costs: Costs
    margin_rate: Positive
    quote_to_account: Positive
    overnight: OvernightTerms = Field(default_factory=OvernightTerms)


def load_market(path: Path) -> Market:
    return Market.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def load_candles(path: Path) -> list[Candle]:
    """CSV as written by ``ats fetch``. Times must carry a time zone."""
    with path.open(newline="", encoding="utf-8") as handle:
        candles = [
            Candle(
                open_time=datetime.fromisoformat(row["open_time"]),
                close_time=datetime.fromisoformat(row["close_time"]),
                open=Decimal(row["open"]),
                high=Decimal(row["high"]),
                low=Decimal(row["low"]),
                close=Decimal(row["close"]),
                volume=Decimal(row["volume"]),
            )
            for row in csv.DictReader(handle)
        ]
    if not candles:
        raise ValueError(f"no candles in {path}")
    return candles
