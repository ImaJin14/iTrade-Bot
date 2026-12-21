"""Scheduled economic events from a file the owner keeps up to date.

CSV columns: time (with time zone), currency, impact, title. The first line must be
``# covers <from> <until>``: outside that period the answer is "unknown", not "no news".
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path


@dataclass(frozen=True)
class Event:
    at: datetime
    currency: str
    impact: str
    title: str


@dataclass(frozen=True)
class EconomicCalendar:
    covers_from: datetime
    covers_until: datetime
    events: tuple[Event, ...]

    def near(
        self, currencies: set[str], now: datetime, before: timedelta, after: timedelta
    ) -> Event | None:
        """A high-impact event close to now for any of these currencies."""
        for event in self.events:
            relevant = event.impact == "high" and event.currency in currencies
            if relevant and event.at - before <= now <= event.at + after:
                return event
        return None

    def blocked(
        self, currencies: set[str], now: datetime, before: timedelta, after: timedelta
    ) -> bool | None:
        if not self.covers_from <= now <= self.covers_until - before:
            return None
        return self.near(currencies, now, before, after) is not None


def load_calendar(path: Path) -> EconomicCalendar:
    with path.open(newline="", encoding="utf-8") as handle:
        words = handle.readline().split()
        if words[:2] != ["#", "covers"] or len(words) != 4:
            raise ValueError("the first line must be: # covers <from> <until>")
        start, end = (datetime.fromisoformat(w) for w in words[2:])
        events = tuple(
            Event(
                datetime.fromisoformat(row["time"]),
                row["currency"].upper(),
                row["impact"].lower(),
                row["title"],
            )
            for row in csv.DictReader(handle)
        )
    if any(moment.tzinfo is None for moment in (start, end, *(e.at for e in events))):
        raise ValueError("calendar times need a time zone, such as 2026-12-21T13:30:00+00:00")
    return EconomicCalendar(start, end, events)
