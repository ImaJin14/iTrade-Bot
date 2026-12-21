"""Candle-by-candle backtest using the same strategy, risk and order code as trading."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import Decimal

from ats.audit import AuditLog
from ats.control import SystemControl
from ats.execution import ExecutionError, OrderManager, OrderType, client_order_id
from ats.marketdata import MarketView, check_series, resample
from ats.models import FIXED_DURATIONS, Candle, Timeframe, TradeSetup
from ats.paper import ClosedTrade, PaperBroker
from ats.pipeline import consider
from ats.qualification import Check, Conditions
from ats.risk import Portfolio, RiskDecision, RiskEngine, RiskLimits
from ats.strategy import StrategyEngine, StrategySpec, StrategyVerdict

ZERO = Decimal(0)


@dataclass(frozen=True)
class Report:
    trades: int
    net_profit: Decimal
    win_rate: Decimal | None
    profit_factor: Decimal | None
    expectancy_r: Decimal | None
    max_drawdown: Decimal
    longest_losing_streak: int
    total_costs: Decimal
    strategy_hash: str
    waived_checks: tuple[str, ...]
    # Set when a safety limit stopped trading before the data ran out.
    halted: str | None = None
    rejections: dict[str, int] = field(default_factory=dict)


def summarise(
    trades: Sequence[ClosedTrade],
    equity: Sequence[Decimal],
    strategy_hash: str,
    waived: Collection[Check] = (),
    rejections: dict[str, int] | None = None,
) -> Report:
    """Undefined statistics stay None: no trades is not a 0% win rate."""
    wins = [t.pnl for t in trades if t.pnl > 0]
    losses = [t.pnl for t in trades if t.pnl < 0]
    peak = drawdown = ZERO
    for value in equity:
        peak = max(peak, value)
        if peak > 0:
            drawdown = max(drawdown, (peak - value) / peak)
    streak = longest = 0
    for trade in trades:
        streak = streak + 1 if trade.pnl < 0 else 0
        longest = max(longest, streak)
    count = len(trades)
    return Report(
        trades=count,
        net_profit=sum((t.pnl for t in trades), ZERO),
        win_rate=Decimal(len(wins)) / count if count else None,
        profit_factor=sum(wins, ZERO) / -sum(losses, ZERO) if losses else None,
        expectancy_r=sum((t.r_multiple for t in trades), ZERO) / count if count else None,
        max_drawdown=drawdown,
        longest_losing_streak=longest,
        total_costs=sum((t.costs for t in trades), ZERO),
        strategy_hash=strategy_hash,
        waived_checks=tuple(sorted(waived)),
        rejections=rejections or {},
    )


def strategy_timeframes(spec: StrategySpec) -> set[Timeframe]:
    """Every timeframe the strategy's blocks read."""
    rules = [*spec.mandatory, *spec.confirmations, *spec.optional_filters]
    settings = [spec.proposer_params, *(rule.params for rule in rules)]
    names = ("timeframe", "entry_timeframe")
    return {Timeframe(p[name]) for p in settings for name in names if name in p}


def run_backtest(
    *,
    engine: StrategyEngine,
    limits: RiskLimits,
    broker: PaperBroker,
    control: SystemControl,
    audit: AuditLog,
    instrument_key: str,
    candles: Sequence[Candle],
    timeframes: Collection[Timeframe],
    base: Timeframe,
    day_offset: timedelta = timedelta(0),
    max_cost_share: Decimal = Decimal("0.2"),
    waived: Collection[Check] = (),
    order_type: OrderType = OrderType.LIMIT,
) -> Report:
    """Replay one instrument. Decisions at a close can only fill from the next candle."""
    if not candles:
        raise ValueError("no candles")
    check_series(candles)
    end = candles[-1].close_time
    series: dict[Timeframe, Sequence[Candle]] = {base: candles}
    for timeframe in set(timeframes) - {base}:
        if FIXED_DURATIONS.get(timeframe, timedelta(days=28)) < FIXED_DURATIONS[base]:
            raise ValueError(f"the strategy needs {timeframe} candles, but the data is {base}")
        series[timeframe] = resample(candles, timeframe, now=end, day_offset=day_offset)

    risk_engine = RiskEngine(limits)
    clock = [candles[0].close_time]
    orders = OrderManager(":memory:", broker, control, audit, clock=lambda: clock[0])
    instrument = broker.instruments[instrument_key]
    costs = broker.costs[instrument_key]
    rejections: Counter[str] = Counter()
    counted: set[tuple[str, str]] = set()

    for candle in candles:
        clock[0] = candle.close_time
        broker.on_candle(instrument_key, candle)
        orders.reconcile()
        if control.halt_reason is None and (stops := risk_engine.halts(broker.portfolio())):
            control.halt("; ".join(stops))
            orders.cancel_all_pending()
        view = MarketView(series, candle.close_time)
        setup = engine.propose(view, instrument_key)
        if setup is None or orders.status(client_order_id(setup)) is not None:
            continue
        portfolio = broker.portfolio()
        rate = broker.fx(instrument.quote_currency, candle.close_time)

        def assess(
            _: StrategyVerdict,
            setup: TradeSetup = setup,
            portfolio: Portfolio = portfolio,
            rate: Decimal = rate,
        ) -> RiskDecision:
            return risk_engine.assess(
                setup,
                instrument,
                portfolio,
                costs,
                quote_to_account=rate,
                margin_rate=broker.margin_rate[instrument_key],
            )

        result, decision, record = consider(
            engine,
            view,
            setup,
            instrument,
            costs,
            assess,
            Conditions(),
            max_cost_share=max_cost_share,
            waived=waived,
            live=False,
        )
        kind = "setup.accepted" if result.accepted else "setup.rejected"
        audit.record(kind, record, at=candle.close_time)
        if not result.accepted:
            # A setup is offered on many candles; count each reason once per setup.
            fresh = {(client_order_id(setup), reason) for reason in result.reasons} - counted
            counted |= fresh
            rejections.update(reason for _, reason in fresh)
            continue
        expires = candle.close_time + timedelta(minutes=engine.spec.order_lifetime_minutes or 0)
        try:
            orders.submit(setup, decision, order_type, expires_at=expires)
        except ExecutionError as error:
            rejections[str(error)] += 1
    orders.close()
    report = summarise(
        broker.closed,
        [value for _, value in broker.equity_curve],
        engine.spec.content_hash,
        waived,
        dict(rejections),
    )
    return replace(report, halted=control.halt_reason)
