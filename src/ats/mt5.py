"""MetaTrader 5, demo accounts only.

The official package runs on Windows beside the terminal. This adapter refuses any
account that the terminal does not report as a demo account, and checks again before
every order. Orders are recognised by their magic number, which brokers do not alter.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ats.book import Snapshot, TradeResult
from ats.execution import Order, OrderStatus, OrderType, VenueRejected, VenueReport
from ats.market import Market
from ats.models import (
    FIXED_DURATIONS,
    AssetClass,
    Candle,
    ContractKind,
    Instrument,
    Side,
    Timeframe,
)
from ats.risk import Costs, Exposure

FRAMES = {
    Timeframe.M1: "M1", Timeframe.M5: "M5", Timeframe.M15: "M15", Timeframe.M30: "M30",
    Timeframe.H1: "H1", Timeframe.H4: "H4", Timeframe.D1: "D1", Timeframe.W1: "W1",
}  # fmt: skip
# Answers that prove no order exists. Anything else might mean it was placed.
REFUSED = {
    10006, 10013, 10014, 10015, 10016, 10017, 10018, 10019, 10022, 10026, 10027, 10030, 10033,
    10034, 10035, 10040, 10044,
}  # fmt: skip
HISTORY = timedelta(days=40)


class Mt5Error(RuntimeError):
    pass


def magic_number(client_id: str) -> int:
    return int(client_id.removeprefix("ats")[:15], 16)


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


class Mt5Demo:
    """Prices and account in one object, because the terminal provides both."""

    name = "mt5-demo"
    is_live = False

    def __init__(self, api: Any, state: Path | str, *, server_timezone: str) -> None:
        self._api = api
        self._zone = ZoneInfo(server_timezone)
        self.markets: dict[str, Market] = {}
        self._planned: dict[str, Decimal] = {}
        if not api.initialize():
            raise Mt5Error(f"cannot reach the MetaTrader 5 terminal: {api.last_error()}")
        self._require_demo()
        self._db = sqlite3.connect(str(state), isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS ids (magic INTEGER PRIMARY KEY, client TEXT)")

    def _require_demo(self) -> Any:
        account = self._api.account_info()
        if account is None:
            raise Mt5Error("the terminal is not signed in to an account")
        if account.trade_mode != self._api.ACCOUNT_TRADE_MODE_DEMO:
            raise Mt5Error("this is not a demo account; real accounts are not supported")
        return account

    def _get(self, value: Any, what: str) -> Any:
        """MetaTrader answers None on failure and an empty result when there is nothing."""
        if value is None:
            raise Mt5Error(f"{what} failed: {self._api.last_error()}")
        return value

    # --- time: the terminal labels its server's wall clock as if it were UTC ----------

    def _to_utc(self, stamp: float) -> datetime:
        wall = datetime.fromtimestamp(stamp, UTC).replace(tzinfo=self._zone)
        return wall.astimezone(UTC)

    def _to_server(self, moment: datetime) -> datetime:
        return moment.astimezone(self._zone).replace(tzinfo=UTC)

    # --- prices -----------------------------------------------------------------------

    def add_market(
        self,
        symbol: str,
        asset_class: AssetClass,
        kind: ContractKind,
        costs: Costs,
        group: str | None = None,
    ) -> str:
        """Load the broker's own contract terms. Nothing is assumed from the name."""
        if not self._api.symbol_select(symbol, True):
            raise Mt5Error(f"the broker has no symbol {symbol}")
        info = self._get(self._api.symbol_info(symbol), symbol)
        instrument = Instrument(
            venue=self.name,
            symbol=symbol,
            asset_class=asset_class,
            kind=kind,
            quote_currency=info.currency_profit,
            contract_size=_dec(info.trade_contract_size),
            tick_size=_dec(info.trade_tick_size),
            size_step=_dec(info.volume_step),
            min_size=_dec(info.volume_min),
            max_size=_dec(info.volume_max),
            correlation_group=group,
        )
        self.markets[instrument.key] = Market(
            instrument=instrument,
            costs=costs,
            margin_rate=Decimal(1),
            quote_to_account=Decimal(1),
        )
        self._planned[instrument.key] = costs.spread
        self._refresh(instrument.key)
        return instrument.key

    def _refresh(self, key: str) -> None:
        """Conversion rate, margin and spread move with the market."""
        market = self.markets[key]
        inst = market.instrument
        info = self._get(self._api.symbol_info(inst.symbol), inst.symbol)
        rate = _dec(info.trade_tick_value) / (inst.tick_size * inst.contract_size)
        margin = self._get(
            self._api.order_calc_margin(
                self._api.ORDER_TYPE_BUY, inst.symbol, float(inst.min_size), info.ask
            ),
            "margin calculation",
        )
        notional = inst.min_size * inst.contract_size * _dec(info.ask) * rate
        spread = max(self._planned[key], _dec(info.ask) - _dec(info.bid))
        self.markets[key] = market.model_copy(
            update={
                "quote_to_account": rate,
                "margin_rate": max(_dec(margin) / notional, Decimal("0.0001")),
                "costs": market.costs.model_copy(update={"spread": spread}),
            }
        )

    def candles(
        self, symbol: str, timeframe: Timeframe, since: datetime, until: datetime | None = None
    ) -> list[Candle]:
        end = until or datetime.now(UTC)
        frame = getattr(self._api, f"TIMEFRAME_{FRAMES[timeframe]}")
        rows = self._get(
            self._api.copy_rates_range(symbol, frame, self._to_server(since), self._to_server(end)),
            f"{symbol} prices",
        )
        size = FIXED_DURATIONS[timeframe].total_seconds()
        found = [
            Candle(
                open_time=self._to_utc(int(r["time"])),
                close_time=self._to_utc(int(r["time"]) + size),
                open=_dec(r["open"]),
                high=_dec(r["high"]),
                low=_dec(r["low"]),
                close=_dec(r["close"]),
                volume=_dec(r["tick_volume"]),
            )
            for r in rows
        ]
        return [c for c in found if c.open_time >= since and c.close_time <= end]

    def on_candle(self, key: str, candle: Candle) -> None:
        """The broker moves the account by itself."""

    # --- orders -----------------------------------------------------------------------

    def _tick(self, price: Decimal, inst: Instrument) -> float:
        return float((price / inst.tick_size).to_integral_value() * inst.tick_size)

    def submit(self, order: Order) -> VenueReport:
        self._require_demo()
        inst = self.markets[order.instrument_key].instrument
        api, buy = self._api, order.side is Side.BUY
        magic = magic_number(order.client_id)
        self._db.execute("INSERT OR IGNORE INTO ids VALUES (?,?)", (magic, order.client_id))
        request: dict[str, Any] = {
            "symbol": inst.symbol,
            "volume": float(order.size),
            "sl": self._tick(order.stop_loss, inst),
            "tp": self._tick(order.take_profit, inst),
            "magic": magic,
            "comment": order.client_id[:16],
        }
        if order.type is OrderType.LIMIT:
            request |= {
                "action": api.TRADE_ACTION_PENDING,
                "type": api.ORDER_TYPE_BUY_LIMIT if buy else api.ORDER_TYPE_SELL_LIMIT,
                "price": self._tick(order.price, inst),
                "type_filling": api.ORDER_FILLING_RETURN,
                "type_time": api.ORDER_TIME_GTC,
            }
            if order.expires_at is not None:
                request["type_time"] = api.ORDER_TIME_SPECIFIED
                request["expiration"] = int(self._to_server(order.expires_at).timestamp())
        else:
            request |= self._deal(inst.symbol, buy)
        self._send(request)
        report = self.lookup(order.client_id)
        if report is None:
            raise Mt5Error("the order was accepted but is not visible yet")
        return report

    def _deal(self, symbol: str, buy: bool) -> dict[str, Any]:
        api = self._api
        info = self._get(api.symbol_info(symbol), symbol)
        fill_or_kill = info.filling_mode & 1
        return {
            "action": api.TRADE_ACTION_DEAL,
            "type": api.ORDER_TYPE_BUY if buy else api.ORDER_TYPE_SELL,
            "price": info.ask if buy else info.bid,
            "type_filling": api.ORDER_FILLING_FOK if fill_or_kill else api.ORDER_FILLING_IOC,
            "type_time": api.ORDER_TIME_GTC,
        }

    def _send(self, request: dict[str, Any]) -> None:
        result = self._get(self._api.order_send(request), "sending the order")
        if result.retcode in REFUSED:
            raise VenueRejected(f"{result.retcode} {result.comment}")
        if result.retcode not in (
            self._api.TRADE_RETCODE_DONE,
            self._api.TRADE_RETCODE_PLACED,
            self._api.TRADE_RETCODE_DONE_PARTIAL,
        ):
            raise Mt5Error(f"unclear answer {result.retcode} {result.comment}")

    def _span(self) -> tuple[datetime, datetime]:
        now = datetime.now(UTC)
        return self._to_server(now - HISTORY), self._to_server(now + timedelta(days=1))

    def lookup(self, client_id: str) -> VenueReport | None:
        api, magic = self._api, magic_number(client_id)
        terminal = self._get(api.terminal_info(), "terminal state")
        if not terminal.connected:
            raise Mt5Error("the terminal is not connected to the broker")
        for p in self._get(api.positions_get(), "reading positions"):
            if p.magic == magic:
                return VenueReport(OrderStatus.FILLED, _dec(p.volume), _dec(p.price_open))
        for o in self._get(api.orders_get(), "reading orders"):
            if o.magic == magic:
                return VenueReport(OrderStatus.WORKING)
        for o in self._get(api.history_orders_get(*self._span()), "reading order history"):
            if o.magic != magic:
                continue
            filled = _dec(o.volume_initial) - _dec(o.volume_current)
            if filled > 0:
                return VenueReport(OrderStatus.FILLED, filled, _dec(o.price_open))
            if o.state == api.ORDER_STATE_REJECTED:
                return VenueReport(OrderStatus.REJECTED)
            return VenueReport(OrderStatus.CANCELLED)
        return None

    def cancel(self, client_id: str) -> VenueReport:
        magic = magic_number(client_id)
        for o in self._get(self._api.orders_get(), "reading orders"):
            if o.magic == magic:
                self._send({"action": self._api.TRADE_ACTION_REMOVE, "order": o.ticket})
        report = self.lookup(client_id)
        if report is None:
            raise Mt5Error("the broker does not show this order")
        return report

    def close_position(self, client_id: str) -> None:
        self._require_demo()
        for p in self._get(self._api.positions_get(), "reading positions"):
            if self._name(p) == client_id:
                buy = p.type == self._api.POSITION_TYPE_BUY
                self._send(
                    self._deal(p.symbol, not buy)
                    | {
                        "symbol": p.symbol,
                        "volume": p.volume,
                        "position": p.ticket,
                        "magic": p.magic,
                    }
                )
                return
        raise ValueError("no such open position")

    # --- account ----------------------------------------------------------------------

    def _name(self, item: Any) -> str:
        """Our id for our own orders; the ticket for trades the owner made by hand."""
        row = self._db.execute("SELECT client FROM ids WHERE magic=?", (item.magic,)).fetchone()
        return str(row[0]) if row and item.magic else f"manual-{item.ticket}"

    def _exposure(self, item: Any, volume: float, price: float, *, pending: bool) -> Exposure:
        """Manual trades count too: they use the same money."""
        key = f"{self.name}:{item.symbol}"
        market = self.markets.get(key)
        if market is None:
            raise Mt5Error(f"there is an open {item.symbol} trade, but it is not in the settings")
        value = _dec(volume) * market.instrument.contract_size * market.quote_to_account
        distance = abs(_dec(price) - _dec(item.sl)) if item.sl else _dec(price)
        notional = value * _dec(price)
        return Exposure(
            market.instrument, value * distance, notional, notional * market.margin_rate, pending
        )

    def snapshot(self) -> Snapshot:
        account = self._require_demo()
        for key in self.markets:
            self._refresh(key)
        positions = self._get(self._api.positions_get(), "reading positions")
        orders = self._get(self._api.orders_get(), "reading orders")
        exposures = {
            self._name(p): self._exposure(p, p.volume, p.price_open, pending=False)
            for p in positions
        } | {
            self._name(o): self._exposure(o, o.volume_current, o.price_open, pending=True)
            for o in orders
        }
        return Snapshot(
            _dec(account.equity), exposures, self._closed({p.ticket for p in positions})
        )

    def _closed(self, still_open: set[int]) -> list[TradeResult]:
        deals: dict[int, list[Any]] = {}
        for d in self._get(self._api.history_deals_get(*self._span()), "reading deals"):
            if d.position_id:
                deals.setdefault(d.position_id, []).append(d)
        found = []
        for position, parts in deals.items():
            parts.sort(key=lambda d: d.time)
            opening = parts[0]
            if position in still_open or opening.entry != self._api.DEAL_ENTRY_IN:
                continue
            pnl = sum(
                (_dec(d.profit) + _dec(d.swap) + _dec(d.commission) + _dec(d.fee) for d in parts),
                Decimal(0),
            )
            row = self._db.execute(
                "SELECT client FROM ids WHERE magic=?", (opening.magic,)
            ).fetchone()
            name = str(row[0]) if row and opening.magic else f"manual-{position}"
            found.append(
                TradeResult(name, self._to_utc(opening.time), self._to_utc(parts[-1].time), pnl)
            )
        return found

    def _view(self, item: Any, volume: float, buy: bool) -> dict[str, Any]:
        return {
            "id": self._name(item),
            "instrument": f"{self.name}:{item.symbol}",
            "side": Side.BUY if buy else Side.SELL,
            "size": volume,
            "entry": item.price_open,
            "stop_loss": item.sl or None,
            "take_profit": item.tp or None,
        }

    def positions_view(self) -> list[dict[str, Any]]:
        return [
            self._view(p, p.volume, p.type == self._api.POSITION_TYPE_BUY)
            | {"opened_at": self._to_utc(p.time).isoformat(), "profit": p.profit + p.swap}
            for p in self._get(self._api.positions_get(), "reading positions")
        ]

    def orders_view(self) -> list[dict[str, Any]]:
        buys = (self._api.ORDER_TYPE_BUY_LIMIT, self._api.ORDER_TYPE_BUY)
        return [
            self._view(o, o.volume_current, o.type in buys)
            for o in self._get(self._api.orders_get(), "reading orders")
        ]

    def trades_view(self) -> list[dict[str, Any]]:
        positions = self._get(self._api.positions_get(), "reading positions")
        trades = self._closed({p.ticket for p in positions})
        return [
            {"id": t.client_id, "profit": t.pnl, "closed_at": t.closed_at.isoformat()}
            for t in sorted(trades, key=lambda t: t.closed_at, reverse=True)
        ]
