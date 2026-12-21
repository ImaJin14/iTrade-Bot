"""One risk book for every account. All trading processes share the same file.

Each venue reports its equity, open exposure and closed trades. Before an order is
sent, its risk is reserved here inside a single database lock, so two engines can
never both use the last of a limit.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ats.models import Instrument
from ats.risk import Exposure, Portfolio, RiskDecision

ZERO = Decimal(0)


@dataclass(frozen=True)
class TradeResult:
    client_id: str
    opened_at: datetime
    closed_at: datetime
    pnl: Decimal


@dataclass(frozen=True)
class Snapshot:
    """What one account looks like now, in that account's currency."""

    equity: Decimal
    exposures: Mapping[str, Exposure]
    closed: Sequence[TradeResult] = ()


class StaleBook(RuntimeError):
    """A venue has not reported recently, so total risk is unknown."""


class RiskBook:
    def __init__(self, path: Path | str, *, max_age: timedelta) -> None:
        self._max_age = max_age
        self._db = sqlite3.connect(str(path), isolation_level=None, timeout=30)
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS venues (name TEXT PRIMARY KEY, equity TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS exposures (venue TEXT, client_id TEXT, body TEXT,
                reserved INTEGER, PRIMARY KEY (venue, client_id));
            CREATE TABLE IF NOT EXISTS trades (venue TEXT, client_id TEXT, opened REAL,
                closed REAL, closed_at TEXT, pnl TEXT, PRIMARY KEY (venue, client_id));
            CREATE TABLE IF NOT EXISTS marks (name TEXT PRIMARY KEY, period TEXT, value TEXT);
            """
        )

    def update(
        self, venue: str, snapshot: Snapshot, now: datetime, rate: Decimal = Decimal(1)
    ) -> None:
        """Replace what is known about one venue. ``rate`` converts to the book's currency."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            self._db.execute(
                "INSERT OR REPLACE INTO venues VALUES (?,?,?)",
                (venue, str(snapshot.equity * rate), now.isoformat()),
            )
            # A reservation the venue does not show yet is kept until it is released.
            self._db.execute("DELETE FROM exposures WHERE venue=? AND reserved=0", (venue,))
            for client_id, exposure in snapshot.exposures.items():
                self._put(venue, client_id, _scaled(exposure, rate), reserved=False)
            self._db.executemany(
                "INSERT OR IGNORE INTO trades VALUES (?,?,?,?,?,?)",
                [
                    (
                        venue,
                        t.client_id,
                        t.opened_at.timestamp(),
                        t.closed_at.timestamp(),
                        t.closed_at.isoformat(),
                        str(t.pnl * rate),
                    )
                    for t in snapshot.closed
                ],
            )
            self._db.executemany(
                "DELETE FROM exposures WHERE venue=? AND client_id=?",
                [(venue, t.client_id) for t in snapshot.closed],
            )
            self._roll(now)
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def _put(self, venue: str, client_id: str, exposure: Exposure, *, reserved: bool) -> None:
        body = {
            "instrument": exposure.instrument.model_dump(mode="json"),
            "risk": str(exposure.risk),
            "notional": str(exposure.notional),
            "margin": str(exposure.margin),
            "pending": exposure.pending,
        }
        self._db.execute(
            "INSERT OR REPLACE INTO exposures VALUES (?,?,?,?)",
            (venue, client_id, json.dumps(body), int(reserved)),
        )

    def _equity(self) -> Decimal:
        rows = self._db.execute("SELECT equity FROM venues").fetchall()
        return sum((Decimal(r[0]) for r in rows), ZERO)

    def _mark(self, name: str) -> tuple[str, Decimal] | None:
        row = self._db.execute("SELECT period, value FROM marks WHERE name=?", (name,)).fetchone()
        return (row[0], Decimal(row[1])) if row else None

    def _roll(self, now: datetime) -> None:
        equity = self._equity()
        count = self._db.execute("SELECT COUNT(*) FROM venues").fetchone()[0]
        known = self._mark("venues")
        if known is not None and int(known[1]) != count:
            # A new account adds money that was not earned: restart every reference point.
            self._db.execute("DELETE FROM marks WHERE name IN ('day','week','month','peak')")
        self._db.execute("INSERT OR REPLACE INTO marks VALUES ('venues','',?)", (str(count),))
        for name, period in _periods(now).items():
            mark = self._mark(name)
            if mark is None or mark[0] != period:
                self._db.execute(
                    "INSERT OR REPLACE INTO marks VALUES (?,?,?)", (name, period, str(equity))
                )
        peak = self._mark("peak")
        if peak is None or equity > peak[1]:
            self._db.execute("INSERT OR REPLACE INTO marks VALUES ('peak','',?)", (str(equity),))

    def portfolio(self, now: datetime) -> Portfolio:
        rows = self._db.execute("SELECT name, at FROM venues").fetchall()
        if not rows:
            raise StaleBook("no venue has reported yet")
        for name, at in rows:
            if now - datetime.fromisoformat(at) > self._max_age:
                raise StaleBook(f"{name} last reported at {at}")

        def start(name: str) -> Decimal:
            mark = self._mark(name)
            assert mark is not None  # written by every update
            return mark[1]

        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        month = day.replace(day=1)
        trades = [
            (opened, closed, at, Decimal(pnl))
            for opened, closed, at, pnl in self._db.execute(
                "SELECT opened, closed, closed_at, pnl FROM trades ORDER BY closed"
            )
        ]
        reviewed = self._mark("reviewed")
        streak = 0
        for _, closed, _, pnl in reversed(trades):
            if pnl >= 0 or (reviewed is not None and Decimal(closed) <= reviewed[1]):
                break
            streak += 1
        exposures = [_load(body) for (body,) in self._db.execute("SELECT body FROM exposures")]
        held = sum(not e.pending for e in exposures)
        # Open positions count as today's trades: too strict after midnight, never too loose.
        return Portfolio(
            equity=self._equity(),
            day_start_equity=start("day"),
            week_start_equity=start("week"),
            month_start_equity=start("month"),
            peak_equity=start("peak"),
            exposures=tuple(exposures),
            consecutive_losses=streak,
            trades_today=held + sum(t[0] >= day.timestamp() for t in trades),
            losses_today=sum(t[1] > day.timestamp() and t[3] < 0 for t in trades),
            trades_this_month=held + sum(t[0] >= month.timestamp() for t in trades),
            last_loss_at=max(
                (datetime.fromisoformat(t[2]) for t in trades if t[3] < 0), default=None
            ),
        )

    def reserve(
        self,
        venue: str,
        client_id: str,
        instrument: Instrument,
        assess: Callable[[Portfolio], RiskDecision],
        now: datetime,
    ) -> RiskDecision:
        """Assess against the whole book and hold the risk, as one step."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            decision = assess(self.portfolio(now))
            if decision.approved:
                exposure = Exposure(
                    instrument, decision.risk, decision.notional, decision.margin, pending=True
                )
                self._put(venue, client_id, exposure, reserved=True)
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        return decision

    def release(self, venue: str, client_id: str) -> None:
        """Only when the order certainly does not exist, or the venue now reports it."""
        self._db.execute(
            "DELETE FROM exposures WHERE venue=? AND client_id=? AND reserved=1", (venue, client_id)
        )

    def reserved(self, venue: str) -> list[str]:
        rows = self._db.execute(
            "SELECT client_id FROM exposures WHERE venue=? AND reserved=1", (venue,)
        )
        return [r[0] for r in rows]

    def acknowledge_losses(self, now: datetime) -> None:
        """A person has reviewed the losing streak; start counting again."""
        self._db.execute(
            "INSERT OR REPLACE INTO marks VALUES ('reviewed','',?)", (str(now.timestamp()),)
        )

    def close(self) -> None:
        self._db.close()


def _periods(now: datetime) -> dict[str, str]:
    year, week, _ = now.isocalendar()
    return {"day": f"{now:%Y-%m-%d}", "week": f"{year}-{week}", "month": f"{now:%Y-%m}"}


def _scaled(e: Exposure, rate: Decimal) -> Exposure:
    return Exposure(e.instrument, e.risk * rate, e.notional * rate, e.margin * rate, e.pending)


def _load(body: str) -> Exposure:
    data = json.loads(body)
    return Exposure(
        Instrument.model_validate(data["instrument"]),
        Decimal(data["risk"]),
        Decimal(data["notional"]),
        Decimal(data["margin"]),
        data["pending"],
    )
