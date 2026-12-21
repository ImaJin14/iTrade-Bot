"""The trading loop: fetch closed candles, move the account, manage risk, decide, record.

Works the same for the paper account and for a broker demo account. After downtime it
catches up on fills but never enters on an old signal.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from ats.audit import AuditLog
from ats.backtest import strategy_timeframes
from ats.blocks import WINDOW
from ats.book import RiskBook, StaleBook
from ats.calendar import EconomicCalendar
from ats.control import Mode, SystemControl
from ats.execution import ExecutionError, OrderManager, OrderStatus, client_order_id
from ats.marketdata import MarketView, check_series
from ats.models import FIXED_DURATIONS, Candle, Timeframe, TradeSetup
from ats.pipeline import consider
from ats.qualification import Check, Conditions
from ats.regime import Regime, Volatility, classify
from ats.risk import RiskDecision, RiskEngine, RiskLimits
from ats.runtime import Runtime
from ats.strategy import StrategyEngine, StrategyVerdict
from ats.venues import Account, PriceSource

FINISHED = (OrderStatus.REJECTED, OrderStatus.CANCELLED)


@dataclass(frozen=True)
class LoopSettings:
    waived: frozenset[Check] = frozenset()
    blocked_regimes: frozenset[str] = frozenset()
    max_cost_share: Decimal = Decimal("0.2")
    news_before: timedelta = timedelta(minutes=30)
    news_after: timedelta = timedelta(minutes=30)


class TradingLoop:
    def __init__(
        self,
        *,
        engine: StrategyEngine,
        limits: RiskLimits,
        account: Account,
        source: PriceSource,
        orders: OrderManager,
        control: SystemControl,
        audit: AuditLog,
        book: RiskBook,
        runtime: Runtime,
        settings: LoopSettings,
        calendar: EconomicCalendar | None = None,
        last_candle: Mapping[str, datetime] | None = None,
    ) -> None:
        self._engine, self._limits, self._risk = engine, limits, RiskEngine(limits)
        self._account, self._source, self._orders = account, source, orders
        self._control, self._audit, self._book = control, audit, book
        self._runtime, self._settings, self._calendar = runtime, settings, calendar
        frames = strategy_timeframes(engine.spec)
        if unsupported := frames - FIXED_DURATIONS.keys():
            raise ValueError(f"the loop cannot trade on {sorted(unsupported)} candles")
        self._frames = sorted(frames, key=lambda t: FIXED_DURATIONS[t])
        self._base = self._frames[0]
        allowed = {_plain(name) for name in engine.spec.instruments or ()}
        for market in account.markets.values():
            if _plain(market.instrument.symbol) not in allowed:
                raise ValueError(f"the strategy does not list {market.instrument.symbol}")
        self._history: dict[tuple[str, Timeframe], list[Candle]] = {}
        self._seen = dict(last_candle or {})
        self._decided = dict(self._seen)
        self._logged: dict[str, tuple[str, ...]] = {}
        self._regimes: dict[str, Regime | None] = {}
        self._problems: dict[str, str] = {}

    def step(self, now: datetime) -> None:
        """One pass. A failing market or venue stops new entries there, not the loop."""
        self._problems = {}
        for key in self._account.markets:
            try:
                self._fetch(key, now)
                self._advance(key)
            except Exception as error:  # network, venue or data trouble
                self._problems[key] = repr(error)
        try:
            self._sync(now)
            self._commands(now)
            self._guard(now)
            if self._control.mode is not Mode.RESEARCH:
                for key in self._account.markets:
                    if key not in self._problems:
                        self._decide(key, now)
            self._sync(now)
        except Exception as error:
            self._problems["account"] = repr(error)
        for name, problem in self._problems.items():
            self._audit.record("loop.problem", {"where": name, "error": problem}, at=now)
        self._publish(now)

    # --- prices --------------------------------------------------------------

    def _fetch(self, key: str, now: datetime) -> None:
        symbol = self._account.markets[key].instrument.symbol
        for frame in self._frames:
            held = self._history.setdefault((key, frame), [])
            size = FIXED_DURATIONS[frame]
            if held and held[-1].close_time + size > now:
                continue
            # Weekends and holidays leave holes, so ask for more time than WINDOW candles.
            since = held[-1].close_time if held else now - size * WINDOW * 3 // 2
            new = [
                c
                for c in self._source.candles(symbol, frame, since, now)
                if c.close_time <= now and (not held or c.open_time >= held[-1].close_time)
            ]
            check_series(new)
            held.extend(new)
            del held[: -2 * WINDOW]

    def _advance(self, key: str) -> None:
        candles = self._history[key, self._base]
        if not candles:
            raise ValueError("no closed candles yet")
        if key not in self._seen:
            candles = candles[-1:]  # a new account starts now, not in the past
        for candle in candles:
            if key not in self._seen or candle.close_time > self._seen[key]:
                self._account.on_candle(key, candle)
                self._seen[key] = candle.close_time

    # --- account and safety ----------------------------------------------------

    def _sync(self, now: datetime) -> None:
        self._orders.reconcile()
        snapshot = self._account.snapshot()
        self._book.update(self._account.name, snapshot, now)
        for client_id in self._book.reserved(self._account.name):
            status = self._orders.status(client_id)
            # The venue shows it, or it certainly never existed. Unknown orders stay reserved.
            if client_id in snapshot.exposures or status is None or status in FINISHED:
                self._book.release(self._account.name, client_id)

    def _guard(self, now: datetime) -> None:
        if self._control.halt_reason is None:
            if stops := self._risk.halts(self._book.portfolio(now)):
                self._control.halt("; ".join(stops))
        if self._control.halt_reason is not None:
            self._orders.cancel_all_pending()

    def _commands(self, now: datetime) -> None:
        for number, name, argument in self._runtime.waiting():
            try:
                result = self._command(name, argument, now)
            except Exception as error:
                result = f"failed: {error}"
            self._runtime.finish(number, result)
            self._audit.record(
                "command", {"name": name, "argument": argument, "result": result}, at=now
            )
        self._sync(now)

    def _command(self, name: str, argument: str, now: datetime) -> str:
        if name == "cancel_pending":
            outcome = self._orders.cancel_all_pending()
            unsure = sum(s is OrderStatus.UNKNOWN for s in outcome.values())
            return f"{len(outcome) - unsure} cancelled" + (f", {unsure} unknown" if unsure else "")
        if name == "acknowledge_losses":
            self._book.acknowledge_losses(now)
            return "done"
        ids = [str(p["id"]) for p in self._account.positions_view()]
        if name == "close":
            if argument not in ids:
                raise ValueError("no such open position")
            ids = [argument]
        failed = []
        for client_id in ids:
            try:
                self._account.close_position(client_id)
            except Exception as error:  # keep closing the others
                failed.append(f"{client_id}: {error}")
        if failed:
            raise RuntimeError(f"{len(ids) - len(failed)} closed; " + "; ".join(failed))
        return f"{len(ids)} closed"

    # --- decisions -------------------------------------------------------------

    def _decide(self, key: str, now: datetime) -> None:
        market = self._account.markets[key]
        base = self._history[key, self._base]
        latest = base[-1].close_time
        fresh = now - latest < FIXED_DURATIONS[self._base]
        self._regimes[key] = classify(base)
        if self._decided.get(key) == latest or not fresh:
            return
        for frame in self._frames:
            candles = self._history[key, frame]
            if not candles or candles[-1].close_time + FIXED_DURATIONS[frame] <= latest:
                raise ValueError(f"{frame} candles are late")
        self._decided[key] = latest
        view = MarketView({f: self._history[key, f] for f in self._frames}, latest)
        setup = self._engine.propose(view, key)
        if setup is None:
            return
        client_id = client_order_id(setup)
        if self._orders.status(client_id) is not None:
            return

        def assess(verdict: StrategyVerdict) -> RiskDecision:
            def ask(portfolio: Any) -> RiskDecision:
                return self._risk.assess(
                    setup,
                    market.instrument,
                    portfolio,
                    market.costs,
                    quote_to_account=market.quote_to_account,
                    margin_rate=market.margin_rate,
                )

            if not verdict.authorised:
                return ask(self._book.portfolio(now))
            return self._book.reserve(self._account.name, client_id, market.instrument, ask, now)

        result, decision, record = consider(
            self._engine,
            view,
            setup,
            market.instrument,
            market.costs,
            assess,
            self._conditions(key, now),
            max_cost_share=self._settings.max_cost_share,
            waived=self._settings.waived,
            live=self._account.is_live,
        )
        if not result.accepted:
            self._book.release(self._account.name, client_id)
            if self._logged.get(client_id) != result.reasons:
                self._logged[client_id] = result.reasons
                self._audit.record("setup.rejected", record, at=now)
            return
        self._audit.record("setup.accepted", record, at=now)
        self._send(setup, decision, now)

    def _send(self, setup: TradeSetup, decision: RiskDecision, now: datetime) -> None:
        life = timedelta(minutes=self._engine.spec.order_lifetime_minutes or 0)
        try:
            self._orders.submit(setup, decision, expires_at=now + life)
        except ExecutionError as error:
            self._book.release(self._account.name, client_order_id(setup))
            self._audit.record("order.refused", {"reason": str(error)}, at=now)

    def _conditions(self, key: str, now: datetime) -> Conditions:
        regime = self._regimes.get(key)
        blocked = self._settings.blocked_regimes
        news = None
        if self._calendar is not None:
            news = self._calendar.blocked(
                _currencies(self._account.markets[key].instrument.symbol),
                now,
                self._settings.news_before,
                self._settings.news_after,
            )
        return Conditions(
            regime_suitable=regime.label not in blocked if regime and blocked else None,
            volatility_ok=regime.volatility is not Volatility.ABNORMAL if regime else None,
            major_event_near=news,
            venue_operational=True,  # its prices and account were both read in this pass
        )

    # --- dashboard -------------------------------------------------------------

    def _publish(self, now: datetime) -> None:
        state: dict[str, Any] = {
            "at": now.isoformat(),
            "account": self._account.name,
            "strategy": {"version": self._engine.spec.version, "id": self._engine.spec.id},
            "problems": self._problems,
            "positions": self._account.positions_view(),
            "orders": self._account.orders_view(),
            "trades": self._account.trades_view()[:50],
            "markets": [
                {
                    "instrument": key,
                    "price": candles[-1].close if candles else None,
                    "at": candles[-1].close_time.isoformat() if candles else None,
                    "regime": regime.label if (regime := self._regimes.get(key)) else None,
                }
                for key in self._account.markets
                for candles in (self._history.get((key, self._base), []),)
            ],
        }
        try:
            p = self._book.portfolio(now)
        except StaleBook as error:
            state["problems"] = self._problems | {"risk": str(error)}
        else:
            lim = self._limits
            risk = sum((e.risk for e in p.exposures), Decimal(0))
            notional = sum((e.notional for e in p.exposures), Decimal(0))
            classes: dict[str, Decimal] = {}
            for e in p.exposures:
                name = e.instrument.asset_class.value
                classes[name] = classes.get(name, Decimal(0)) + e.notional
            state["money"] = {
                "equity": p.equity,
                "free_margin": p.equity - sum((e.margin for e in p.exposures), Decimal(0)),
                "day": p.equity - p.day_start_equity,
                "week": p.equity - p.week_start_equity,
                "month": p.equity - p.month_start_equity,
                "exposure": classes,
            }
            state["limits"] = [
                _use("Loss today", _drop(p.day_start_equity, p.equity), lim.daily_loss),
                _use("Loss this week", _drop(p.week_start_equity, p.equity), lim.weekly_loss),
                _use("Loss this month", _drop(p.month_start_equity, p.equity), lim.monthly_loss),
                _use("Drawdown", _drop(p.peak_equity, p.equity), lim.max_drawdown),
                _use("Risk in the market", risk / p.equity, lim.max_portfolio_risk),
                _use("Leverage", notional / p.equity, lim.max_leverage, "x"),
                _use("Trades today", Decimal(p.trades_today), Decimal(lim.max_trades_per_day), ""),
                _use("Losses today", Decimal(p.losses_today), Decimal(lim.max_losses_per_day), ""),
                _use(
                    "Losses in a row",
                    Decimal(p.consecutive_losses),
                    Decimal(lim.max_consecutive_losses),
                    "",
                ),
            ]
        self._runtime.publish(state)


def _plain(symbol: str) -> str:
    return symbol.partition(":")[0].replace("/", "").replace(".", "").upper()


def _currencies(symbol: str) -> set[str]:
    """Currencies in a pair. Index and gold prices react to dollar news."""
    plain = _plain(symbol)
    return {plain[:3], plain[3:6]} if len(plain) == 6 and plain.isalpha() else {"USD"}


def _drop(start: Decimal, now: Decimal) -> Decimal:
    return max(Decimal(0), (start - now) / start) if start > 0 else Decimal(1)


def _use(name: str, used: Decimal, limit: Decimal, unit: str = "%") -> dict[str, object]:
    scale = 100 if unit == "%" else 1
    return {
        "name": name,
        "used": round(float(used) * scale, 2),
        "limit": round(float(limit) * scale, 2),
        "unit": unit,
    }
