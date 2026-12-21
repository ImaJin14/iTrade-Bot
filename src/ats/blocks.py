"""Ready-made rule blocks that a strategy file can combine without writing code.

Every threshold is a required parameter: these blocks define what a term can mean,
and the strategy file decides which meaning is used. docs/BLOCKS.md describes them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import time
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, ValidationError, field_validator

from ats.marketdata import MarketView
from ats.models import Candle, Frozen, Side, Timeframe, TradeSetup
from ats.strategy import Registry, RuleResult, StrategySpec

# Closed candles each block looks back over. Structure older than this is ignored.
WINDOW = 500


@dataclass(frozen=True)
class Swing:
    index: int
    price: Decimal
    is_high: bool


@dataclass(frozen=True)
class Break:
    index: int
    side: Side
    kind: Literal["initial", "bos", "choch"]
    swing_index: int


def find_swings(candles: Sequence[Candle], strength: int) -> list[Swing]:
    """A swing needs ``strength`` lower highs (or higher lows) on both sides."""
    found = []
    for i in range(strength, len(candles) - strength):
        around = [*candles[i - strength : i], *candles[i + 1 : i + strength + 1]]
        if all(c.high < candles[i].high for c in around):
            found.append(Swing(i, candles[i].high, True))
        if all(c.low > candles[i].low for c in around):
            found.append(Swing(i, candles[i].low, False))
    return found


def find_breaks(candles: Sequence[Candle], strength: int, by: str) -> list[Break]:
    """Breaks of the latest confirmed swing, in order.

    With the prior direction it is a BOS, against it a CHOCH. The first break in the
    window has no prior direction and is neither.
    """
    confirmed: dict[int, list[Swing]] = {}
    for swing in find_swings(candles, strength):
        confirmed.setdefault(swing.index + strength + 1, []).append(swing)
    high: Swing | None = None
    low: Swing | None = None
    trend: Side | None = None
    found = []
    for i, candle in enumerate(candles):
        for swing in confirmed.get(i, ()):
            if swing.is_high:
                high = swing
            else:
                low = swing
        top, bottom = (candle.close,) * 2 if by == "close" else (candle.high, candle.low)
        up = high is not None and top > high.price
        down = low is not None and bottom < low.price
        if not (up or down):
            continue
        rising = candle.close >= candle.open if up and down else up
        side, swing_hit = (Side.BUY, high) if rising else (Side.SELL, low)
        assert swing_hit is not None
        kind: Literal["initial", "bos", "choch"] = (
            "initial" if trend is None else "bos" if trend is side else "choch"
        )
        found.append(Break(i, side, kind, swing_hit.index))
        trend = side
        high, low = (None if up else high), (None if down else low)
    return found


def find_sweeps(
    candles: Sequence[Candle], strength: int, reclaim_within: int
) -> list[tuple[int, Side]]:
    """Price trades past a swing, then closes back inside. A swept low is a BUY event."""
    found = []
    for swing in find_swings(candles, strength):
        for i in range(swing.index + strength + 1, len(candles)):
            c = candles[i]
            if not (c.high > swing.price if swing.is_high else c.low < swing.price):
                continue
            for j in range(i, min(i + reclaim_within, len(candles))):
                close = candles[j].close
                if close < swing.price if swing.is_high else close > swing.price:
                    found.append((j, Side.SELL if swing.is_high else Side.BUY))
                    break
            break  # only the first visit to a level can be its sweep
    return sorted(found, key=lambda s: s[0])


def average_true_range(candles: Sequence[Candle], period: int) -> Decimal | None:
    """Simple average of the last ``period`` true ranges."""
    if len(candles) < period + 1:
        return None
    ranges = [
        max(c.high, p.close) - min(c.low, p.close)
        for p, c in zip(candles[-period - 1 :], candles[-period:], strict=False)
    ]
    return sum(ranges, Decimal(0)) / period


# --- parameters -------------------------------------------------------------------


class Structure(Frozen):
    timeframe: Timeframe
    swing_strength: int = Field(ge=1, le=50)
    break_by: Literal["close", "wick"]


class StructureBreak(Structure):
    kind: Literal["bos", "choch", "any"]
    within_candles: int = Field(ge=1, le=WINDOW)


class Sweep(Frozen):
    timeframe: Timeframe
    swing_strength: int = Field(ge=1, le=50)
    reclaim_within: int = Field(ge=1, le=50)
    within_candles: int = Field(ge=1, le=WINDOW)


class SweepThenChoch(Structure):
    reclaim_within: int = Field(ge=1, le=50)
    max_gap: int = Field(ge=0, le=WINDOW)
    within_candles: int = Field(ge=1, le=WINDOW)


class Session(Frozen):
    timezone: str
    windows: list[tuple[time, time]] = Field(min_length=1)
    weekdays: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = Field(min_length=1)

    @field_validator("timezone")
    @classmethod
    def _known(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception:
            raise ValueError(
                f"unknown time zone {value!r}, use a name like Africa/Douala"
            ) from None
        return value


class MovingAverage(Frozen):
    timeframe: Timeframe
    period: int = Field(ge=2, le=WINDOW)


class StopSize(Frozen):
    timeframe: Timeframe
    atr_period: int = Field(ge=2, le=200)
    min_atr: Decimal = Field(ge=0)
    max_atr: Decimal = Field(gt=0)


class BlockSearch(Structure):
    kind: Literal["bos", "choch", "any"]
    zone: Literal["body", "range"]
    max_age_candles: int = Field(ge=1, le=WINDOW)


class ReturnedToBlock(BlockSearch):
    entry_timeframe: Timeframe
    within_candles: int = Field(ge=1, le=WINDOW)


class LiquidityAhead(Frozen):
    timeframe: Timeframe
    swing_strength: int = Field(ge=1, le=50)


class OrderBlock(BlockSearch):
    entry_at: Literal["near_edge", "middle", "far_edge"]
    require_untouched: bool
    atr_period: int = Field(ge=2, le=200)
    stop_buffer_atr: Decimal = Field(ge=0)
    target_r: Decimal = Field(gt=0)


# --- rules ------------------------------------------------------------------------


def _latest(breaks: Sequence[Break], kind: str) -> Break | None:
    return next((b for b in reversed(breaks) if kind in ("any", b.kind)), None)


def _trend(view: MarketView, setup: TradeSetup, p: Structure) -> RuleResult:
    breaks = find_breaks(view.closed(p.timeframe, WINDOW), p.swing_strength, p.break_by)
    if not breaks:
        return RuleResult(False, f"no {p.timeframe} structure yet")
    return RuleResult(breaks[-1].side is setup.side, f"{p.timeframe} direction {breaks[-1].side}")


def _structure_break(view: MarketView, setup: TradeSetup, p: StructureBreak) -> RuleResult:
    candles = view.closed(p.timeframe, WINDOW)
    last = _latest(find_breaks(candles, p.swing_strength, p.break_by), p.kind)
    if last is None:
        return RuleResult(False, f"no {p.kind} on {p.timeframe}")
    age = len(candles) - 1 - last.index
    passed = last.side is setup.side and age < p.within_candles
    return RuleResult(passed, f"{last.side} {last.kind} {age} candles ago")


def _sweep(view: MarketView, setup: TradeSetup, p: Sweep) -> RuleResult:
    candles = view.closed(p.timeframe, WINDOW)
    mine = [
        i for i, s in find_sweeps(candles, p.swing_strength, p.reclaim_within) if s is setup.side
    ]
    if not mine:
        return RuleResult(False, "no sweep")
    age = len(candles) - 1 - mine[-1]
    return RuleResult(age < p.within_candles, f"sweep {age} candles ago")


def _sweep_then_choch(view: MarketView, setup: TradeSetup, p: SweepThenChoch) -> RuleResult:
    candles = view.closed(p.timeframe, WINDOW)
    choch = _latest(find_breaks(candles, p.swing_strength, p.break_by), "choch")
    if choch is None or choch.side is not setup.side:
        return RuleResult(False, "no choch in the trade direction")
    age = len(candles) - 1 - choch.index
    gaps = [
        choch.index - i
        for i, side in find_sweeps(candles, p.swing_strength, p.reclaim_within)
        if side is setup.side and i <= choch.index
    ]
    if not gaps:
        return RuleResult(False, "choch without an earlier sweep")
    passed = min(gaps) <= p.max_gap and age < p.within_candles
    return RuleResult(passed, f"sweep {min(gaps)} candles before a choch {age} candles ago")


def _session(view: MarketView, setup: TradeSetup, p: Session) -> RuleResult:
    local = view.as_of.astimezone(ZoneInfo(p.timezone))
    names = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    now = local.time()
    inside = any(
        start <= now < end if start < end else now >= start or now < end for start, end in p.windows
    )
    passed = inside and names[local.weekday()] in p.weekdays
    return RuleResult(passed, f"{names[local.weekday()]} {now:%H:%M} {p.timezone}")


def _moving_average(view: MarketView, setup: TradeSetup, p: MovingAverage) -> RuleResult:
    candles = view.closed(p.timeframe, p.period)
    if len(candles) < p.period:
        return RuleResult(False, "not enough candles")
    average = sum((c.close for c in candles), Decimal(0)) / p.period
    close = candles[-1].close
    passed = (close - average) * setup.side.sign > 0
    return RuleResult(passed, f"close {close}, average {average:.5f}")


def _stop_size(view: MarketView, setup: TradeSetup, p: StopSize) -> RuleResult:
    atr = average_true_range(view.closed(p.timeframe, p.atr_period + 1), p.atr_period)
    if not atr:
        return RuleResult(False, "no ATR yet")
    size = abs(setup.entry - setup.stop_loss) / atr
    return RuleResult(p.min_atr <= size <= p.max_atr, f"stop is {size:.2f} ATR")


@dataclass(frozen=True)
class Zone:
    side: Side
    candle: Candle
    near: Decimal
    far: Decimal
    break_index: int


def _find_zone(candles: Sequence[Candle], p: BlockSearch) -> Zone | None:
    """The last opposite candle before the leg that made the latest matching break."""
    last = _latest(find_breaks(candles, p.swing_strength, p.break_by), p.kind)
    if last is None or len(candles) - 1 - last.index >= p.max_age_candles:
        return None
    buy, sign = last.side is Side.BUY, last.side.sign
    leg = range(last.swing_index, last.index + 1)
    origin = min(leg, key=lambda i: (candles[i].low if buy else -candles[i].high, -i))
    for i in range(origin, last.swing_index - 1, -1):
        c = candles[i]
        if (c.close - c.open) * sign < 0:
            low, high = sorted((c.open, c.close)) if p.zone == "body" else (c.low, c.high)
            near, far = (high, low) if buy else (low, high)
            return Zone(last.side, c, near, far, last.index)
    return None


def _order_block(view: MarketView, key: str, p: OrderBlock) -> TradeSetup | None:
    """Limit order at the order block."""
    candles = view.closed(p.timeframe, WINDOW)
    zone = _find_zone(candles, p)
    atr = average_true_range(candles, p.atr_period)
    if zone is None or atr is None:
        return None
    buy, sign = zone.side is Side.BUY, zone.side.sign
    near, far = zone.near, zone.far
    entry = {"near_edge": near, "middle": (near + far) / 2, "far_edge": far}[p.entry_at]
    since = candles[zone.break_index + 1 :]
    if p.require_untouched and any(c.low <= near if buy else c.high >= near for c in since):
        return None
    stop = (zone.candle.low if buy else zone.candle.high) - sign * p.stop_buffer_atr * atr
    risk = (entry - stop) * sign
    target = entry + sign * p.target_r * risk
    if risk <= 0 or (candles[-1].close - entry) * sign <= 0 or min(stop, target) <= 0:
        return None
    return TradeSetup(
        instrument_key=key,
        side=zone.side,
        entry=entry,
        stop_loss=stop,
        take_profit=target,
        # The break identifies the setup, so one order block can only be ordered once.
        created_at=candles[zone.break_index].close_time,
        strategy_id="",
        strategy_version="",
        strategy_hash="",
    )


def _returned(view: MarketView, setup: TradeSetup, p: ReturnedToBlock) -> RuleResult:
    """Price came back to a higher-timeframe order block that still holds."""
    candles = view.closed(p.timeframe, WINDOW)
    zone = _find_zone(candles, p)
    if zone is None or zone.side is not setup.side:
        return RuleResult(False, f"no {p.timeframe} order block in the trade direction")
    sign = zone.side.sign
    confirmed = candles[zone.break_index]
    if any((c.close - zone.far) * sign < 0 for c in candles[zone.break_index + 1 :]):
        return RuleResult(False, f"{p.timeframe} order block was closed through")
    low, high = sorted((zone.near, zone.far))
    recent = view.closed(p.entry_timeframe, p.within_candles)
    touched = any(
        c.open_time >= confirmed.close_time and c.low <= high and c.high >= low for c in recent
    )
    return RuleResult(touched, f"{p.timeframe} block {low} to {high}")


def _liquidity_ahead(view: MarketView, setup: TradeSetup, p: LiquidityAhead) -> RuleResult:
    """An untaken swing high rests above a buy, or an untaken swing low below a sell."""
    candles = view.closed(p.timeframe, WINDOW)
    buy = setup.side is Side.BUY
    prices = [
        s.price
        for s in find_swings(candles, p.swing_strength)
        if s.is_high is buy
        and (s.price - setup.entry) * setup.side.sign > 0
        and all(c.high <= s.price if buy else c.low >= s.price for c in candles[s.index + 1 :])
    ]
    if not prices:
        return RuleResult(False, f"no untaken {p.timeframe} liquidity ahead")
    return RuleResult(True, f"liquidity at {min(prices) if buy else max(prices)}")


Check = Callable[[MarketView, TradeSetup, Any], RuleResult]
RULES: dict[str, tuple[type[Frozen], Check]] = {
    "trend_direction": (Structure, _trend),
    "structure_break": (StructureBreak, _structure_break),
    "liquidity_sweep": (Sweep, _sweep),
    "sweep_then_choch": (SweepThenChoch, _sweep_then_choch),
    "returned_to_order_block": (ReturnedToBlock, _returned),
    "liquidity_ahead": (LiquidityAhead, _liquidity_ahead),
    "session": (Session, _session),
    "moving_average_side": (MovingAverage, _moving_average),
    "stop_size": (StopSize, _stop_size),
}
SETUPS: dict[str, tuple[type[Frozen], Callable[[MarketView, str, Any], TradeSetup | None]]] = {
    "order_block_limit": (OrderBlock, _order_block)
}


def builtin_registry() -> Registry:
    registry = Registry()

    def add_rule(name: str, model: type[Frozen], check: Check) -> None:
        def run(view: MarketView, setup: TradeSetup, params: Mapping[str, Any]) -> RuleResult:
            return check(view, setup, model.model_validate(dict(params)))

        registry.evaluators[name] = run

    for name, (model, check) in RULES.items():
        add_rule(name, model, check)
    for name, (setup_model, build) in SETUPS.items():

        def propose(
            view: MarketView,
            spec: StrategySpec,
            key: str,
            model: type[Frozen] = setup_model,
            build: Callable[[MarketView, str, Any], TradeSetup | None] = build,
        ) -> TradeSetup | None:
            return build(view, key, model.model_validate(spec.proposer_params))

        registry.proposers[name] = propose
    return registry


def problems(spec: StrategySpec) -> list[str]:
    """Everything that stops this strategy from running, in plain words."""
    found = [f"{name}: not answered" for name in spec.missing()]
    rules = [*spec.mandatory, *spec.confirmations, *spec.optional_filters]
    ids = [rule.id for rule in rules]
    found += [f"rule {i}: id is used twice" for i in sorted({i for i in ids if ids.count(i) > 1})]

    def check(label: str, name: str, known: Mapping[str, Any], params: dict[str, Any]) -> None:
        if name not in known:
            found.append(f"{label}: unknown block {name!r}; choose from {', '.join(known)}")
            return
        try:
            known[name][0].model_validate(params)
        except ValidationError as error:
            for item in error.errors(include_url=False):
                where = ".".join(str(part) for part in item["loc"])
                blank = item["type"] == "missing" or item["input"] is None
                found.append(f"{label}: {where}: {'not answered' if blank else item['msg']}")

    for rule in rules:
        check(f"rule {rule.id}", rule.evaluator, RULES, rule.params)
    if spec.proposer is not None:
        check("proposer", spec.proposer, SETUPS, spec.proposer_params)
    return found
