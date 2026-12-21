"""Load saved candles and a market's contract terms and costs from files."""

from __future__ import annotations

import csv
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from pydantic import Field

from ats.marketdata import check_series, find_gaps
from ats.models import FIXED_DURATIONS, Candle, Frozen, Instrument, Positive, Timeframe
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


def save_candles(path: Path, candles: list[Candle]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["open_time", "close_time", "open", "high", "low", "close", "volume"])
        for c in candles:
            times = (c.open_time.isoformat(), c.close_time.isoformat())
            writer.writerow([*times, c.open, c.high, c.low, c.close, c.volume])


def read_mt5_export(path: Path, timeframe: Timeframe, server_timezone: str) -> list[Candle]:
    """A bar export from MetaTrader 5. Its times are the broker's clock, so the zone is needed."""
    raw = path.read_bytes()
    text = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    rows = csv.DictReader(text.splitlines(), delimiter="\t" if "\t" in text else ",")
    names = {"<DATE>", "<OPEN>", "<HIGH>", "<LOW>", "<CLOSE>", "<TICKVOL>"}
    if missing := names - set(rows.fieldnames or ()):
        raise ValueError(f"not a MetaTrader 5 bar export, missing {sorted(missing)}")
    zone, size = ZoneInfo(server_timezone), FIXED_DURATIONS[timeframe]
    found = []
    for row in rows:
        wall = datetime.strptime(
            f"{row['<DATE>']} {row.get('<TIME>') or '00:00:00'}", "%Y.%m.%d %H:%M:%S"
        )
        found.append(
            Candle(
                open_time=wall.replace(tzinfo=zone).astimezone(UTC),
                close_time=(wall + size).replace(tzinfo=zone).astimezone(UTC),
                open=Decimal(row["<OPEN>"]),
                high=Decimal(row["<HIGH>"]),
                low=Decimal(row["<LOW>"]),
                close=Decimal(row["<CLOSE>"]),
                volume=Decimal(row["<TICKVOL>"]),
            )
        )
    if not found:
        raise ValueError(f"no candles in {path}")
    steps = [b.open_time - a.open_time for a, b in zip(found, found[1:], strict=False)]
    if steps and min(steps) < size - timedelta(hours=1):
        raise ValueError(f"these candles are shorter than {timeframe}")
    check_series(found)
    return found


def weekday_gaps(candles: list[Candle]) -> list[tuple[datetime, datetime]]:
    """Holes that a normal weekend does not explain. Holidays and night breaks appear here."""
    return [
        (start, end)
        for start, end in find_gaps(candles)
        if not (start.weekday() in (4, 5) and end - start <= timedelta(days=3))
    ]
