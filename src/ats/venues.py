"""What the trading loop needs from an account, and the paper account that survives restarts."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from ats.book import Snapshot, TradeResult
from ats.execution import Order, VenueAdapter, VenueReport
from ats.market import Market
from ats.models import Candle, Timeframe
from ats.paper import PaperBroker


class PriceSource(Protocol):
    def candles(
        self, symbol: str, timeframe: Timeframe, since: datetime, until: datetime | None = None
    ) -> list[Candle]: ...


class Account(VenueAdapter, Protocol):
    @property
    def markets(self) -> Mapping[str, Market]: ...

    def on_candle(self, key: str, candle: Candle) -> None:
        """Paper accounts move here. Real venues move by themselves."""
        ...

    def snapshot(self) -> Snapshot: ...

    def positions_view(self) -> list[dict[str, Any]]: ...

    def orders_view(self) -> list[dict[str, Any]]: ...

    def trades_view(self) -> list[dict[str, Any]]: ...

    def close_position(self, client_id: str) -> None: ...


class PaperAccount:
    """A PaperBroker whose every input is stored. A restart replays them to the same state."""

    is_live = False

    def __init__(self, path: Path | str, equity: Decimal, markets: Mapping[str, Market]) -> None:
        self.name = "paper"
        self.markets = markets
        self._db = sqlite3.connect(str(path), isolation_level=None)
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS journal (seq INTEGER PRIMARY KEY, kind TEXT, body TEXT)"
        )
        terms = {k: m.model_dump(mode="json") for k, m in markets.items()}
        setup = json.dumps({"equity": str(equity), "markets": terms}, sort_keys=True)
        first = self._db.execute("SELECT body FROM journal WHERE kind='start'").fetchone()
        if first is None:
            self._write("start", setup)
        elif first[0] != setup:
            raise ValueError(
                "the paper account was started with other markets, costs or equity; "
                "use a new --state folder to start again"
            )
        self.broker = PaperBroker(
            cash=equity,
            instruments={k: m.instrument for k, m in markets.items()},
            costs={k: m.costs for k, m in markets.items()},
            fx=self._fx,
            margin_rate={k: m.margin_rate for k, m in markets.items()},
            overnight={k: m.overnight.terms() for k, m in markets.items()},
        )
        self.last_candle: dict[str, datetime] = {}
        for kind, body in self._db.execute("SELECT kind, body FROM journal ORDER BY seq"):
            self._apply(kind, body)

    def _fx(self, currency: str, at: datetime) -> Decimal:
        rates = {
            m.quote_to_account
            for m in self.markets.values()
            if m.instrument.quote_currency == currency
        }
        if len(rates) != 1:
            raise ValueError(f"need exactly one conversion rate for {currency}")
        return rates.pop()

    def _write(self, kind: str, body: str) -> None:
        self._db.execute("INSERT INTO journal (kind, body) VALUES (?,?)", (kind, body))

    def _apply(self, kind: str, body: str) -> None:
        if kind == "candle":
            key, _, raw = body.partition("\x1f")
            candle = Candle.model_validate_json(raw)
            self.broker.on_candle(key, candle)
            self.last_candle[key] = candle.close_time
        elif kind == "order":
            self.broker.submit(Order.model_validate_json(body))
        elif kind == "cancel":
            self.broker.cancel(body)
        elif kind == "close":
            self.broker.close_position(body)

    def _do(self, kind: str, body: str) -> None:
        """Apply first: an input the broker refuses must not be replayed later."""
        self._apply(kind, body)
        self._write(kind, body)

    def on_candle(self, key: str, candle: Candle) -> None:
        self._do("candle", f"{key}\x1f{candle.model_dump_json()}")

    def submit(self, order: Order) -> VenueReport:
        if order.client_id not in self.broker.reports:
            self._do("order", order.model_dump_json())
        return self.broker.reports[order.client_id]

    def cancel(self, client_id: str) -> VenueReport:
        if client_id in self.broker.orders:
            self._do("cancel", client_id)
        return self.broker.reports[client_id]

    def lookup(self, client_id: str) -> VenueReport | None:
        return self.broker.lookup(client_id)

    def close_position(self, client_id: str) -> None:
        if client_id not in self.broker.positions:
            raise ValueError("no such open position")
        self._do("close", client_id)

    def snapshot(self) -> Snapshot:
        ids = [*self.broker.orders, *self.broker.positions]
        exposures = dict(zip(ids, self.broker.portfolio().exposures, strict=True))
        closed = [
            TradeResult(t.client_id, t.opened_at, t.closed_at, t.pnl) for t in self.broker.closed
        ]
        return Snapshot(self.broker.equity, exposures, closed)

    def positions_view(self) -> list[dict[str, Any]]:
        return [
            _order_view(p.order)
            | {
                "entry": p.entry,
                "opened_at": p.opened_at.isoformat(),
                "profit": self.broker.open_profit(client_id),
            }
            for client_id, p in self.broker.positions.items()
        ]

    def orders_view(self) -> list[dict[str, Any]]:
        return [_order_view(o) for o in self.broker.orders.values()]

    def trades_view(self) -> list[dict[str, Any]]:
        return [
            {
                "instrument": t.instrument_key,
                "side": t.side,
                "size": t.size,
                "entry": t.entry,
                "exit": t.exit,
                "profit": t.pnl,
                "r": round(t.r_multiple, 2),
                "reason": t.exit_reason,
                "closed_at": t.closed_at.isoformat(),
            }
            for t in reversed(self.broker.closed)
        ]


def _order_view(order: Order) -> dict[str, Any]:
    return {
        "id": order.client_id,
        "instrument": order.instrument_key,
        "side": order.side,
        "size": order.size,
        "entry": order.price,
        "stop_loss": order.stop_loss,
        "take_profit": order.take_profit,
    }
