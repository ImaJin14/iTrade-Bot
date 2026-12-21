"""Judge a strategy on data it was not tuned on, and test whether avoiding some market
conditions would really have helped."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from math import sqrt
from statistics import mean, stdev

from ats.audit import AuditLog
from ats.backtest import run_backtest, strategy_timeframes
from ats.blocks import builtin_registry
from ats.control import Mode, SystemControl
from ats.market import Market
from ats.marketdata import MarketView
from ats.models import AssetClass, Candle
from ats.paper import PaperBroker
from ats.qualification import WAIVABLE
from ats.regime import classify
from ats.risk import RiskLimits
from ats.strategy import StrategyEngine, StrategySpec

# Fewer out-of-sample trades than this cannot separate skill from luck.
ENOUGH = 100

# Small risk and wide limits, so that the rules are measured rather than the account.
MEASURING = RiskLimits.model_validate(
    dict(
        risk_per_trade="0.001", daily_loss="0.9", weekly_loss="0.9", monthly_loss="0.9",
        max_drawdown="0.95", max_portfolio_risk="0.9", max_correlated_risk="0.9",
        max_leverage="1000", max_class_leverage={k: "1000" for k in AssetClass},
        min_free_margin="0", max_open_positions=100, max_pending_orders=2,
        max_consecutive_losses=100000, max_trades_per_day=3, max_losses_per_day=2,
    )
)  # fmt: skip


@dataclass(frozen=True)
class Sample:
    opened: datetime
    closed: datetime
    r: float
    regime: str


@dataclass(frozen=True)
class Average:
    count: int
    mean: float | None
    low: float | None
    high: float | None


def average(values: Sequence[float]) -> Average:
    """Mean with an approximate 95% range. No range is given for fewer than 5 values."""
    if not values:
        return Average(0, None, None, None)
    middle = mean(values)
    if len(values) < 5:
        return Average(len(values), middle, None, None)
    half = 2 * stdev(values) / sqrt(len(values))
    return Average(len(values), middle, middle - half, middle + half)


def measure(spec: StrategySpec, market: Market, candles: Sequence[Candle]) -> list[Sample]:
    """Every trade the rules take, with the market conditions known at its entry."""
    key, base = market.instrument.key, candles[0].timeframe
    broker = PaperBroker(
        cash=Decimal(10_000_000),
        instruments={key: market.instrument},
        costs={key: market.costs},
        fx=lambda currency, at: market.quote_to_account,
        margin_rate={key: market.margin_rate},
        overnight={key: market.overnight.terms()},
    )
    audit = AuditLog(":memory:")
    control = SystemControl(":memory:", audit, spec, MEASURING, code="research")
    control.set_mode(Mode.PAPER, "research")
    run_backtest(
        engine=StrategyEngine(spec, builtin_registry()),
        limits=MEASURING,
        broker=broker,
        control=control,
        audit=audit,
        instrument_key=key,
        candles=candles,
        timeframes=strategy_timeframes(spec),
        base=base,
        waived=WAIVABLE,
    )
    found = []
    for trade in broker.closed:
        seen = MarketView({base: candles}, trade.opened_at).closed(base, 300)
        regime = classify(seen)
        label = regime.label if regime else "unknown"
        found.append(Sample(trade.opened_at, trade.closed_at, float(trade.r_multiple), label))
    return found


@dataclass(frozen=True)
class Fold:
    start: datetime
    end: datetime
    avoided: tuple[str, ...]
    plain: Average
    adaptive: Average


@dataclass(frozen=True)
class WalkForward:
    folds: tuple[Fold, ...]
    plain: Average
    adaptive: Average
    skipped: Average
    verdict: str


def walk_forward(
    trades: Sequence[Sample], start: datetime, end: datetime, folds: int, least: int = 5
) -> WalkForward:
    """Choose which conditions to avoid from the past only, then judge on the next period."""
    if folds < 2:
        raise ValueError("use at least 2 folds")
    size = (end - start) / (folds + 1)
    rows, plain, kept, skipped = [], [], [], []
    for number in range(1, folds + 1):
        begin, finish = start + size * number, start + size * (number + 1)
        past: dict[str, list[float]] = {}
        for t in trades:
            if t.closed <= begin:
                past.setdefault(t.regime, []).append(t.r)
        avoided = tuple(sorted(k for k, v in past.items() if len(v) >= least and mean(v) < 0))
        test = [t for t in trades if begin <= t.opened < finish]
        good = [t.r for t in test if t.regime not in avoided]
        plain += [t.r for t in test]
        kept += good
        skipped += [t.r for t in test if t.regime in avoided]
        rows.append(Fold(begin, finish, avoided, average([t.r for t in test]), average(good)))
    return WalkForward(
        tuple(rows), average(plain), average(kept), average(skipped), _verdict(plain, skipped)
    )


def _verdict(plain: Sequence[float], skipped: Sequence[float]) -> str:
    if len(plain) < ENOUGH:
        return f"NOT ENOUGH DATA: {len(plain)} out-of-sample trades, at least {ENOUGH} needed"
    result, gone = average(plain), average(skipped)
    assert result.low is not None and result.high is not None
    if result.low > 0:
        first = "The rules made money out of sample, beyond what luck easily explains."
    elif result.high < 0:
        first = "The rules lost money out of sample."
    else:
        first = "No clear edge: the out-of-sample result could be luck."
    if gone.high is not None and gone.high < 0 and gone.count >= 30:
        return first + " Avoiding bad conditions helped: keep the adaptive filter."
    return first + " Avoiding conditions did not clearly help: leave the adaptive filter out."
