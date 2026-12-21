"""One decision path, shared by backtests and the trading loop."""

from __future__ import annotations

from collections.abc import Callable, Collection
from decimal import Decimal

from ats.marketdata import MarketView
from ats.models import Instrument, TradeSetup
from ats.qualification import Check, Conditions, Qualification, qualify
from ats.risk import Costs, RiskDecision, round_trip_cost
from ats.strategy import StrategyEngine, StrategyVerdict


def consider(
    engine: StrategyEngine,
    view: MarketView,
    setup: TradeSetup,
    instrument: Instrument,
    costs: Costs,
    assess: Callable[[StrategyVerdict], RiskDecision],
    conditions: Conditions,
    *,
    max_cost_share: Decimal,
    waived: Collection[Check],
    live: bool,
) -> tuple[Qualification, RiskDecision, dict[str, object]]:
    """The verdict on one setup, plus the record to put in the audit log."""
    verdict = engine.evaluate(view, setup)
    decision = assess(verdict)
    result = qualify(
        engine.spec,
        setup,
        verdict,
        decision,
        round_trip_cost(setup.entry, setup.stop_loss, instrument, costs),
        conditions,
        max_cost_share=max_cost_share,
        waived=waived,
        live=live,
    )
    record: dict[str, object] = {
        "setup": setup.model_dump(mode="json"),
        "checks": result.checks,
        "reasons": result.reasons,
        "rules": {k: [v.passed, v.evidence] for k, v in verdict.results.items()},
    }
    return result, decision, record
