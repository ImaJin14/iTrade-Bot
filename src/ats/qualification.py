"""The twelve pre-trade checks. Unknown is treated as failed."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from ats.models import TradeSetup
from ats.risk import RiskDecision
from ats.strategy import StrategySpec, StrategyVerdict


class Check(StrEnum):
    STRATEGY = "strategy_authorises_setup"
    REGIME = "regime_suitable"
    MANDATORY = "mandatory_conditions_met"
    ENTRY = "entry_confirmed"
    STOP = "stop_loss_valid"
    REWARD = "reward_to_risk_met"
    COSTS = "costs_acceptable"
    VOLATILITY = "volatility_within_limits"
    NEWS = "no_major_event"
    EXPOSURE = "portfolio_exposure_acceptable"
    LIQUIDITY = "instrument_liquid"
    VENUE = "venue_operational"


# Checks a research or paper run may skip, by name and on the record, while the
# data source behind them does not exist yet. The rest can never be skipped.
WAIVABLE = frozenset({Check.REGIME, Check.VOLATILITY, Check.NEWS, Check.LIQUIDITY, Check.VENUE})


@dataclass(frozen=True)
class Conditions:
    """Facts from outside the strategy. None means the source gave no answer."""

    regime_suitable: bool | None = None
    volatility_ok: bool | None = None
    major_event_near: bool | None = None
    liquid: bool | None = None
    venue_operational: bool | None = None


@dataclass(frozen=True)
class Qualification:
    accepted: bool
    checks: dict[str, str]
    reasons: tuple[str, ...]
    # Share of confirmation rules that passed. Not a probability of winning.
    heuristic_score: Decimal | None


def qualify(
    spec: StrategySpec,
    setup: TradeSetup,
    verdict: StrategyVerdict,
    risk: RiskDecision,
    round_trip_cost: Decimal,
    conditions: Conditions,
    *,
    max_cost_share: Decimal,
    waived: Collection[Check] = (),
    live: bool,
) -> Qualification:
    if live and waived:
        raise ValueError("checks cannot be waived in live modes")
    if illegal := set(waived) - WAIVABLE:
        raise ValueError(f"these checks cannot be waived: {sorted(illegal)}")

    no_event = None if conditions.major_event_near is None else not conditions.major_event_near
    minimum = spec.minimum_reward_to_risk
    cost_share = round_trip_cost / abs(setup.entry - setup.stop_loss)
    outcomes: dict[Check, bool | None] = {
        Check.STRATEGY: setup.strategy_hash == spec.content_hash,
        Check.REGIME: conditions.regime_suitable,
        Check.MANDATORY: not verdict.failed_mandatory,
        Check.ENTRY: verdict.authorised,
        Check.STOP: (setup.entry - setup.stop_loss) * setup.side.sign > 0,
        Check.REWARD: minimum is not None and setup.reward_to_risk >= minimum,
        Check.COSTS: cost_share <= max_cost_share,
        Check.VOLATILITY: conditions.volatility_ok,
        Check.NEWS: no_event,
        Check.EXPOSURE: risk.approved,
        Check.LIQUIDITY: conditions.liquid,
        Check.VENUE: conditions.venue_operational,
    }
    checks: dict[str, str] = {}
    reasons: list[str] = []
    for check, outcome in outcomes.items():
        if outcome is None and check in waived:
            checks[check] = "waived"
            continue
        checks[check] = "unknown" if outcome is None else "pass" if outcome else "fail"
        if outcome is not True:
            reasons.append(f"{check}: {checks[check]}")
    reasons += [f"mandatory rule failed: {rule}" for rule in verdict.failed_mandatory]
    reasons += [f"risk: {reason}" for reason in risk.reasons]

    total = verdict.confirmations_total
    score = Decimal(verdict.confirmations_passed) / total if total else None
    return Qualification(not reasons, checks, tuple(reasons), score)
