"""Simulated venue used by both paper trading and backtests.

Candles are bid prices; the ask is bid plus spread. When a candle's order of
events is unknowable, the worse outcome is assumed: if stop and target are both
inside one candle, the stop is hit, and a target in the entry candle is ignored.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal

from ats.execution import Order, OrderStatus, OrderType, VenueRejected, VenueReport
from ats.models import Candle, Instrument, Side
from ats.risk import Costs, Exposure, Portfolio, loss_per_unit

ZERO = Decimal(0)
# Account-currency value of one unit of the given quote currency at a time.
FxRate = Callable[[str, datetime], Decimal]


@dataclass(frozen=True)
class Overnight:
    """Charge per size 1 at each daily rollover, in quote currency. Negative is a credit."""

    long: Decimal = ZERO
    short: Decimal = ZERO
    rollover_utc: time = time(22, 0)


@dataclass
class Position:
    order: Order
    entry: Decimal
    opened_at: datetime
    entry_fees: Decimal
    initial_risk: Decimal
    overnight: Decimal = ZERO
    last_seen: datetime | None = None


@dataclass(frozen=True)
class ClosedTrade:
    client_id: str
    instrument_key: str
    strategy_hash: str
    side: Side
    size: Decimal
    entry: Decimal
    exit: Decimal
    opened_at: datetime
    closed_at: datetime
    pnl: Decimal
    costs: Decimal
    initial_risk: Decimal
    exit_reason: str

    @property
    def r_multiple(self) -> Decimal:
        return self.pnl / self.initial_risk


@dataclass
class _Clock:
    day: datetime
    week: datetime
    month: datetime


@dataclass
class PaperBroker:
    """One account. All money is in the account currency."""

    cash: Decimal
    instruments: Mapping[str, Instrument]
    costs: Mapping[str, Costs]
    fx: FxRate
    margin_rate: Mapping[str, Decimal]
    overnight: Mapping[str, Overnight] = field(default_factory=dict)
    name: str = "paper"
    is_live: bool = False

    def __post_init__(self) -> None:
        self.orders: dict[str, Order] = {}
        self.reports: dict[str, VenueReport] = {}
        self.positions: dict[str, Position] = {}
        self.closed: list[ClosedTrade] = []
        self.equity_curve: list[tuple[datetime, Decimal]] = []
        self._last_bid: dict[str, Decimal] = {}
        self._now: datetime | None = None
        self._peak = self._day = self._week = self._month = self.cash
        self._periods: _Clock | None = None
        self._streak_from = 0

    # --- venue adapter -------------------------------------------------------

    def submit(self, order: Order) -> VenueReport:
        if order.client_id in self.reports:
            return self.reports[order.client_id]
        instrument = self.instruments.get(order.instrument_key)
        if instrument is None:
            raise VenueRejected(f"unknown instrument {order.instrument_key}")
        if order.size < instrument.min_size or order.size % instrument.size_step != 0:
            raise VenueRejected(f"invalid size {order.size}")
        self.orders[order.client_id] = order
        return self._report(order.client_id, VenueReport(OrderStatus.WORKING))

    def cancel(self, client_id: str) -> VenueReport:
        if self.orders.pop(client_id, None) is not None:
            return self._report(client_id, VenueReport(OrderStatus.CANCELLED))
        return self.reports[client_id]

    def lookup(self, client_id: str) -> VenueReport | None:
        return self.reports.get(client_id)

    def _report(self, client_id: str, report: VenueReport) -> VenueReport:
        self.reports[client_id] = report
        return report

    # --- simulation ----------------------------------------------------------

    def on_candle(self, key: str, candle: Candle) -> None:
        """Advance one instrument by one closed candle."""
        self._roll_periods(candle.open_time)
        self._now = candle.close_time
        for client_id, position in list(self.positions.items()):
            if position.order.instrument_key == key:
                self._charge_overnight(position, candle)
                self._try_exit(client_id, position, candle, entry_candle=False)
        for order in [o for o in self.orders.values() if o.instrument_key == key]:
            if order.expires_at is not None and candle.open_time >= order.expires_at:
                self.cancel(order.client_id)
                continue
            price = self._fill_price(order, candle)
            if price is not None:
                self._open(order, price, candle)
        self._last_bid[key] = candle.close
        equity = self.equity
        self._peak = max(self._peak, equity)
        self.equity_curve.append((candle.close_time, equity))

    def _fill_price(self, order: Order, candle: Candle) -> Decimal | None:
        costs = self.costs[order.instrument_key]
        if order.type is OrderType.MARKET:
            if order.side is Side.BUY:
                return candle.open + costs.spread + costs.slippage
            return candle.open - costs.slippage
        if order.side is Side.BUY:
            touched = candle.low + costs.spread <= order.price
            return min(candle.open + costs.spread, order.price) if touched else None
        return max(candle.open, order.price) if candle.high >= order.price else None

    def _open(self, order: Order, price: Decimal, candle: Candle) -> None:
        del self.orders[order.client_id]
        self._report(order.client_id, VenueReport(OrderStatus.FILLED, order.size, price))
        fees = self._fees(order, price, candle.open_time, sides=1)
        self.cash -= fees
        position = Position(
            order=order,
            entry=price,
            opened_at=candle.open_time,
            entry_fees=fees,
            initial_risk=self._planned_risk(order, candle.open_time),
        )
        self.positions[order.client_id] = position
        self._charge_overnight(position, candle)
        self._try_exit(order.client_id, position, candle, entry_candle=True)

    def _try_exit(
        self, client_id: str, position: Position, candle: Candle, *, entry_candle: bool
    ) -> None:
        order, costs = position.order, self.costs[position.order.instrument_key]
        # A resting order fills some time after the open, so only a market entry
        # can be stopped at the candle's opening gap in its first candle.
        gap = not entry_candle or order.type is OrderType.MARKET
        if order.side is Side.BUY:
            stop_hit = candle.low <= order.stop_loss
            stop = min(candle.open, order.stop_loss) if gap else order.stop_loss
            stop = min(stop, position.entry) - costs.slippage
            target_hit = candle.high >= order.take_profit
        else:
            stop_hit = candle.high + costs.spread >= order.stop_loss
            stop = max(candle.open + costs.spread, order.stop_loss) if gap else order.stop_loss
            stop = max(stop, position.entry) + costs.slippage
            target_hit = candle.low + costs.spread <= order.take_profit
        if stop_hit:
            self._close(client_id, stop, candle.close_time, "stop_loss")
        elif target_hit and not entry_candle:
            self._close(client_id, order.take_profit, candle.close_time, "take_profit")

    def close_position(self, client_id: str) -> None:
        """Explicit manual close at the last known price. Never triggered by a pause."""
        position = self.positions[client_id]
        assert self._now is not None
        self._close(client_id, self._exit_price(position), self._now, "manual")

    def _close(self, client_id: str, price: Decimal, at: datetime, reason: str) -> None:
        position = self.positions.pop(client_id)
        order = position.order
        gross = self._gross(position, price, at)
        exit_fees = self._fees(order, price, at, sides=0)
        self.cash += gross - exit_fees
        costs = position.entry_fees + exit_fees + position.overnight
        self.closed.append(
            ClosedTrade(
                client_id=client_id,
                instrument_key=order.instrument_key,
                strategy_hash=order.strategy_hash,
                side=order.side,
                size=order.size,
                entry=position.entry,
                exit=price,
                opened_at=position.opened_at,
                closed_at=at,
                pnl=gross - costs,
                costs=costs,
                initial_risk=position.initial_risk,
                exit_reason=reason,
            )
        )

    # --- money ---------------------------------------------------------------

    def _rate(self, key: str, at: datetime) -> Decimal:
        return self.fx(self.instruments[key].quote_currency, at)

    def _gross(self, position: Position, price: Decimal, at: datetime) -> Decimal:
        order = position.order
        contract = self.instruments[order.instrument_key].contract_size
        move = (price - position.entry) * order.side.sign
        return move * order.size * contract * self._rate(order.instrument_key, at)

    def _fees(self, order: Order, price: Decimal, at: datetime, *, sides: int) -> Decimal:
        """Fee on notional each way; the round-trip commission is charged at entry."""
        costs = self.costs[order.instrument_key]
        contract = self.instruments[order.instrument_key].contract_size
        fee = price * order.size * contract * costs.fee_rate
        fee += costs.commission_per_unit * order.size * sides
        return fee * self._rate(order.instrument_key, at)

    def _planned_risk(self, order: Order, at: datetime) -> Decimal:
        """Loss if stopped out, costs included, so a normal stop is about -1R."""
        key = order.instrument_key
        per_unit = loss_per_unit(
            order.price,
            order.stop_loss,
            self.instruments[key],
            self.costs[key],
            self._rate(key, at),
        )
        return per_unit * order.size

    def _charge_overnight(self, position: Position, candle: Candle) -> None:
        key = position.order.instrument_key
        terms = self.overnight.get(key)
        start = position.last_seen or position.opened_at
        position.last_seen = candle.close_time
        if terms is None:
            return
        rollover = datetime.combine(start.date(), terms.rollover_utc, tzinfo=start.tzinfo)
        nights = 0
        while rollover <= candle.close_time:
            nights += rollover > start
            rollover += timedelta(days=1)
        per_night = terms.long if position.order.side is Side.BUY else terms.short
        charge = per_night * position.order.size * nights * self._rate(key, candle.close_time)
        position.overnight += charge
        self.cash -= charge

    def open_profit(self, client_id: str) -> Decimal:
        position = self.positions[client_id]
        at = self._now or position.opened_at
        gross = self._gross(position, self._exit_price(position), at)
        return gross - position.entry_fees - position.overnight

    def _exit_price(self, position: Position) -> Decimal:
        key = position.order.instrument_key
        bid = self._last_bid.get(key, position.entry)
        return bid if position.order.side is Side.BUY else bid + self.costs[key].spread

    @property
    def equity(self) -> Decimal:
        if self._now is None:
            return self.cash
        now = self._now
        return self.cash + sum(
            (self._gross(p, self._exit_price(p), now) for p in self.positions.values()), ZERO
        )

    def _roll_periods(self, at: datetime) -> None:
        day = at.replace(hour=0, minute=0, second=0, microsecond=0)
        new = _Clock(day, day - timedelta(days=day.weekday()), day.replace(day=1))
        old, equity = self._periods, self.equity
        if old is None or new.day != old.day:
            self._day = equity
        if old is None or new.week != old.week:
            self._week = equity
        if old is None or new.month != old.month:
            self._month = equity
        self._periods = new

    def acknowledge_losses(self) -> None:
        """A person has reviewed the losing streak; start counting again."""
        self._streak_from = len(self.closed)

    def portfolio(self) -> Portfolio:
        exposures = [self._exposure(o, o.price, pending=True) for o in self.orders.values()]
        exposures += [self._exposure(p.order, p.entry) for p in self.positions.values()]
        streak = 0
        for trade in reversed(self.closed[self._streak_from :]):
            if trade.pnl >= 0:
                break
            streak += 1
        day = self._periods.day if self._periods else None
        month = self._periods.month if self._periods else None
        opened = [t.opened_at for t in self.closed]
        opened += [p.opened_at for p in self.positions.values()]
        return Portfolio(
            equity=self.equity,
            day_start_equity=self._day,
            week_start_equity=self._week,
            month_start_equity=self._month,
            peak_equity=self._peak,
            exposures=tuple(exposures),
            consecutive_losses=streak,
            trades_today=sum(day is not None and t >= day for t in opened),
            losses_today=sum(
                day is not None and t.closed_at > day and t.pnl < 0 for t in self.closed
            ),
            last_loss_at=max((t.closed_at for t in self.closed if t.pnl < 0), default=None),
            trades_this_month=sum(month is not None and t >= month for t in opened),
        )

    def _exposure(self, order: Order, price: Decimal, pending: bool = False) -> Exposure:
        key = order.instrument_key
        instrument = self.instruments[key]
        at = self._now or order.created_at
        notional = price * order.size * instrument.contract_size * self._rate(key, at)
        return Exposure(
            instrument=instrument,
            risk=self._planned_risk(order, at),
            notional=notional,
            margin=notional * self.margin_rate[key],
            pending=pending,
        )
