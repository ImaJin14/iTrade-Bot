"""Versioned strategy specification and the engine that enforces it.

This module contains no trading rules. Rules come from the strategy file; their
code is registered under an evaluator name. A missing rule, an unknown evaluator
or an evaluator that crashes always means "no trade".
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field

from ats.marketdata import MarketView
from ats.models import Frozen, Timeframe, TradeSetup


class StrategyError(RuntimeError):
    pass


class Rule(Frozen):
    id: str
    description: str
    evaluator: str
    params: dict[str, Any] = Field(default_factory=dict)


class StrategySpec(Frozen):
    """Unanswered fields are null. Nothing is filled in on the owner's behalf."""

    id: str
    version: str
    owner_approved: bool = False

    trend_timeframes: list[Timeframe] | None = None
    entry_timeframe: Timeframe | None = None
    trend_definition: str | None = None
    market_structure_definition: str | None = None
    entry_rules: str | None = None
    exit_rules: str | None = None
    stop_loss_rule: str | None = None
    take_profit_rule: str | None = None
    minimum_reward_to_risk: Decimal | None = Field(default=None, gt=0)
    invalidation_rule: str | None = None
    setup_cancellation_rule: str | None = None
    order_lifetime_minutes: int | None = Field(default=None, ge=1)
    reentry_rule: str | None = None
    sessions: list[str] | None = None
    instruments: list[str] | None = None
    max_trades: str | None = None

    proposer: str | None = None
    proposer_params: dict[str, Any] = Field(default_factory=dict)
    mandatory: list[Rule] = Field(default_factory=list)
    confirmations: list[Rule] = Field(default_factory=list)
    minimum_confirmations: int = Field(default=0, ge=0)
    optional_filters: list[Rule] = Field(default_factory=list)

    def missing(self) -> list[str]:
        optional = {"mandatory", "confirmations", "optional_filters", "proposer_params"}
        gaps = [n for n in type(self).model_fields if n not in optional and self._blank(n)]
        if not self.mandatory:
            gaps.append("mandatory")
        if self.minimum_confirmations > len(self.confirmations):
            gaps.append("confirmations")
        return gaps

    def _blank(self, name: str) -> bool:
        value = getattr(self, name)
        return value is None or value == [] or (isinstance(value, str) and not value.strip())

    @property
    def content_hash(self) -> str:
        """Identity of the exact rules. Stamped on every setup, order and audit row."""
        body = json.dumps(self.model_dump(mode="json"), sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()


def load_strategy(path: Path) -> StrategySpec:
    return StrategySpec.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


@dataclass(frozen=True)
class RuleResult:
    passed: bool
    evidence: str


Evaluator = Callable[[MarketView, TradeSetup, Mapping[str, Any]], RuleResult]
Proposer = Callable[[MarketView, StrategySpec, str], TradeSetup | None]


@dataclass
class Registry:
    evaluators: dict[str, Evaluator] = field(default_factory=dict)
    proposers: dict[str, Proposer] = field(default_factory=dict)


@dataclass(frozen=True)
class StrategyVerdict:
    authorised: bool
    results: dict[str, RuleResult]
    failed_mandatory: tuple[str, ...]
    confirmations_passed: int
    confirmations_total: int


class StrategyEngine:
    def __init__(self, spec: StrategySpec, registry: Registry) -> None:
        if gaps := spec.missing():
            raise StrategyError("strategy is incomplete: " + ", ".join(gaps))
        rules = [*spec.mandatory, *spec.confirmations, *spec.optional_filters]
        ids = [r.id for r in rules]
        if len(ids) != len(set(ids)):
            raise StrategyError("rule ids must be unique")
        if unknown := sorted({r.evaluator for r in rules} - registry.evaluators.keys()):
            raise StrategyError("no code for evaluator(s): " + ", ".join(unknown))
        if spec.proposer not in registry.proposers:
            raise StrategyError(f"no code for proposer: {spec.proposer}")
        self.spec = spec
        self._registry = registry
        self._propose = registry.proposers[spec.proposer]

    def propose(self, view: MarketView, instrument_key: str) -> TradeSetup | None:
        setup = self._propose(view, self.spec, instrument_key)
        if setup is None:
            return None
        # Provenance is stamped here so a proposer cannot misreport it.
        return setup.model_copy(
            update={
                "instrument_key": instrument_key,
                "strategy_id": self.spec.id,
                "strategy_version": self.spec.version,
                "strategy_hash": self.spec.content_hash,
            }
        )

    def evaluate(self, view: MarketView, setup: TradeSetup) -> StrategyVerdict:
        results: dict[str, RuleResult] = {}

        def run(rule: Rule) -> bool:
            try:
                result = self._registry.evaluators[rule.evaluator](view, setup, rule.params)
            except Exception as error:  # a broken rule must block the trade, not the process
                result = RuleResult(False, f"evaluator error: {error!r}")
            results[rule.id] = result
            return result.passed is True

        failed = tuple([r.id for r in self.spec.mandatory if not run(r)])
        confirmed = sum([run(r) for r in self.spec.confirmations])
        for rule in self.spec.optional_filters:
            run(rule)
        enough = confirmed >= self.spec.minimum_confirmations
        return StrategyVerdict(
            authorised=not failed and enough,
            results=results,
            failed_mandatory=failed,
            confirmations_passed=confirmed,
            confirmations_total=len(self.spec.confirmations),
        )
