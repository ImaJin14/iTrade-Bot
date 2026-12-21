"""Venue-independent order management.

Three guarantees: intent is stored before anything is sent, the same setup can
never produce two orders, and an order whose fate is unknown blocks new orders
on that instrument until the venue has answered for it.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from ats.audit import AuditLog
from ats.control import Mode, SystemControl
from ats.models import AwareDatetime, Frozen, Positive, Side, TradeSetup
from ats.risk import RiskDecision


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"


class OrderStatus(StrEnum):
    PENDING_SUBMIT = "pending_submit"
    WORKING = "working"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


UNRESOLVED = (OrderStatus.PENDING_SUBMIT, OrderStatus.UNKNOWN)


class Order(Frozen):
    client_id: str
    instrument_key: str
    side: Side
    type: OrderType
    size: Positive
    price: Positive
    stop_loss: Positive
    take_profit: Positive
    strategy_hash: str
    created_at: AwareDatetime
    expires_at: AwareDatetime | None = None


@dataclass(frozen=True)
class VenueReport:
    status: OrderStatus
    filled_size: Decimal = Decimal(0)
    average_price: Decimal | None = None
    detail: str = ""


class VenueRejected(Exception):
    """The venue definitely refused the order. Any other exception means unknown."""


class VenueAdapter(Protocol):
    name: str
    is_live: bool

    def submit(self, order: Order) -> VenueReport: ...

    def cancel(self, client_id: str) -> VenueReport: ...

    def lookup(self, client_id: str) -> VenueReport | None:
        """Current state, or None when the venue is certain it has no such order."""
        ...


class ExecutionError(RuntimeError):
    pass


def client_order_id(setup: TradeSetup) -> str:
    """Same setup, same id, on any run. Kept to 32 characters for venue limits."""
    parts = (setup.strategy_hash, setup.instrument_key, setup.side, setup.created_at.isoformat())
    return "ats" + hashlib.sha256("|".join(parts).encode()).hexdigest()[:29]


class OrderManager:
    def __init__(
        self,
        path: Path | str,
        adapter: VenueAdapter,
        control: SystemControl,
        audit: AuditLog,
        *,
        settle_time: timedelta = timedelta(seconds=60),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._adapter = adapter
        self._control = control
        self._audit = audit
        self._settle = settle_time
        self._clock = clock
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS orders (client_id TEXT PRIMARY KEY, venue TEXT NOT NULL,"
            " instrument TEXT NOT NULL, status TEXT NOT NULL, filled TEXT NOT NULL,"
            " average TEXT, sent_at TEXT NOT NULL, body TEXT NOT NULL)"
        )

    def _authorise(self, client_id: str, approved_by: str | None) -> None:
        if not self._control.entries_allowed:
            raise ExecutionError("new entries are paused or halted")
        mode = self._control.mode
        if self._adapter.is_live != mode.is_live:
            raise ExecutionError(f"venue {self._adapter.name} is not usable in {mode} mode")
        if mode is Mode.SUPERVISED_LIVE and not approved_by:
            raise ExecutionError(f"order {client_id} needs manual approval")

    def submit(
        self,
        setup: TradeSetup,
        risk: RiskDecision,
        order_type: OrderType = OrderType.LIMIT,
        *,
        approved_by: str | None = None,
        expires_at: datetime | None = None,
    ) -> OrderStatus:
        if not risk.approved or risk.size <= 0:
            raise ExecutionError("the risk engine did not approve this trade")
        client_id = client_order_id(setup)
        if (existing := self.status(client_id)) is not None:
            return existing
        self._authorise(client_id, approved_by)
        if blocked := self.unresolved(setup.instrument_key):
            raise ExecutionError(f"order {blocked[0]} is unresolved; reconcile before trading")

        order = Order(
            client_id=client_id,
            instrument_key=setup.instrument_key,
            side=setup.side,
            type=order_type,
            size=risk.size,
            price=setup.entry,
            stop_loss=setup.stop_loss,
            take_profit=setup.take_profit,
            strategy_hash=setup.strategy_hash,
            created_at=setup.created_at,
            expires_at=expires_at,
        )
        # The primary key makes this the single winner if two processes race.
        inserted = self._db.execute(
            "INSERT OR IGNORE INTO orders VALUES (?,?,?,?,?,?,?,?)",
            (
                client_id,
                self._adapter.name,
                order.instrument_key,
                OrderStatus.PENDING_SUBMIT,
                "0",
                None,
                self._clock().isoformat(),
                order.model_dump_json(),
            ),
        )
        if inserted.rowcount == 0:
            return self.status(client_id) or OrderStatus.UNKNOWN
        self._audit.record(
            "order.intent", {**order.model_dump(mode="json"), "approved_by": approved_by}
        )
        try:
            report = self._adapter.submit(order)
        except VenueRejected as error:
            report = VenueReport(OrderStatus.REJECTED, detail=str(error))
        except Exception as error:  # timeout, dropped connection: it may have been placed
            report = VenueReport(OrderStatus.UNKNOWN, detail=repr(error))
        return self._apply(client_id, report)

    def cancel(self, client_id: str) -> OrderStatus:
        """Allowed in every state, including halted: it only reduces exposure."""
        if self.status(client_id) is None:
            raise ExecutionError(f"no such order: {client_id}")
        try:
            report = self._adapter.cancel(client_id)
        except Exception as error:
            report = VenueReport(OrderStatus.UNKNOWN, detail=repr(error))
        return self._apply(client_id, report)

    def cancel_all_pending(self) -> dict[str, OrderStatus]:
        rows = self._db.execute(
            "SELECT client_id FROM orders WHERE venue=? AND status IN (?,?,?,?)",
            (self._adapter.name, *UNRESOLVED, OrderStatus.WORKING, OrderStatus.PARTIAL),
        ).fetchall()
        return {client_id: self.cancel(client_id) for (client_id,) in rows}

    def reconcile(self) -> dict[str, OrderStatus]:
        """Ask the venue about every order that is not finished. Never resubmits."""
        open_states = (*UNRESOLVED, OrderStatus.WORKING, OrderStatus.PARTIAL)
        marks = ",".join("?" * len(open_states))
        rows = self._db.execute(
            f"SELECT client_id, sent_at FROM orders WHERE venue=? AND status IN ({marks})",
            (self._adapter.name, *open_states),
        ).fetchall()
        outcome = {}
        for client_id, sent_at in rows:
            try:
                report = self._adapter.lookup(client_id)
            except Exception as error:
                report = VenueReport(OrderStatus.UNKNOWN, detail=repr(error))
            if report is None:
                age = self._clock() - datetime.fromisoformat(sent_at)
                # Too soon to trust "not found": the order may still be in flight.
                arrived = age >= self._settle
                report = VenueReport(
                    OrderStatus.REJECTED if arrived else OrderStatus.UNKNOWN,
                    detail="venue has no such order",
                )
            outcome[client_id] = self._apply(client_id, report)
        return outcome

    def status(self, client_id: str) -> OrderStatus | None:
        row = self._db.execute(
            "SELECT status FROM orders WHERE client_id=?", (client_id,)
        ).fetchone()
        return OrderStatus(row[0]) if row else None

    def unresolved(self, instrument_key: str) -> list[str]:
        rows = self._db.execute(
            "SELECT client_id FROM orders WHERE instrument=? AND status IN (?,?)",
            (instrument_key, *UNRESOLVED),
        )
        return [r[0] for r in rows]

    def _apply(self, client_id: str, report: VenueReport) -> OrderStatus:
        previous = self.status(client_id)
        if report.status is OrderStatus.UNKNOWN:
            # Keep the last known fill figures; only the status becomes uncertain.
            self._db.execute(
                "UPDATE orders SET status=? WHERE client_id=?", (report.status, client_id)
            )
        else:
            self._db.execute(
                "UPDATE orders SET status=?, filled=?, average=? WHERE client_id=?",
                (
                    report.status,
                    str(report.filled_size),
                    None if report.average_price is None else str(report.average_price),
                    client_id,
                ),
            )
        if previous is not report.status:
            self._audit.record(
                "order.status",
                {
                    "client_id": client_id,
                    "from": previous,
                    "to": report.status,
                    "filled": report.filled_size,
                    "average": report.average_price,
                    "detail": report.detail,
                },
            )
        return report.status

    def close(self) -> None:
        self._db.close()
