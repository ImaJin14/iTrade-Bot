"""Portfolio-wide risk engine.

Independent of strategies and venues. It sees the whole portfolio, it alone sets
position size, and it only ever makes a trade smaller or refuses it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import yaml
from pydantic import Field, model_validator

from ats.models import (
    AssetClass,
    ContractKind,
    Frozen,
    Instrument,
    NonNegative,
    Positive,
    Side,
    TradeSetup,
)

ZERO = Decimal(0)
Fraction = Decimal


class RiskLimits(Frozen):
    """Fractions are of equity: 0.01 is 1%. ``owner_confirmed`` gates live modes."""

    owner_confirmed: bool = False
    risk_per_trade: Fraction = Field(gt=0, le=Decimal("0.10"))
    daily_loss: Fraction = Field(gt=0, lt=1)
    weekly_loss: Fraction = Field(gt=0, lt=1)
    monthly_loss: Fraction = Field(gt=0, lt=1)
    max_drawdown: Fraction = Field(gt=0, lt=1)
    max_portfolio_risk: Fraction = Field(gt=0, lt=1)
    max_correlated_risk: Fraction = Field(gt=0, lt=1)
    max_leverage: Positive
    max_class_leverage: dict[AssetClass, Positive]
    min_free_margin: Fraction = Field(ge=0, lt=1)
    max_open_positions: int = Field(ge=1)
    max_pending_orders: int = Field(ge=1)
    max_consecutive_losses: int = Field(ge=1)
    max_trades_per_day: int = Field(ge=1)
    max_losses_per_day: int = Field(ge=1)
    max_trades_per_month: int | None = Field(default=None, ge=1)
    # After a loss, only take a setup that formed after that loss closed.
    new_setup_after_loss: bool = True
    correlation_threshold: Fraction = Field(default=Decimal("0.7"), gt=0, le=1)

    @model_validator(mode="after")
    def _coherent(self) -> RiskLimits:
        if not self.risk_per_trade <= self.daily_loss <= self.weekly_loss <= self.monthly_loss:
            raise ValueError("limits must satisfy per-trade <= daily <= weekly <= monthly")
        if self.risk_per_trade > self.max_portfolio_risk:
            raise ValueError("risk_per_trade exceeds max_portfolio_risk")
        if missing := set(AssetClass) - self.max_class_leverage.keys():
            raise ValueError(f"max_class_leverage is missing {sorted(missing)}")
        return self


def load_limits(path: Path) -> RiskLimits:
    return RiskLimits.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


class Costs(Frozen):
    """Trading costs. Prices are in quote currency; fees are fractions of notional."""

    spread: NonNegative
    slippage: NonNegative
    commission_per_unit: NonNegative = ZERO
    fee_rate: NonNegative = ZERO
    expected_holding_cost_per_unit: NonNegative = ZERO


@dataclass(frozen=True)
class Exposure:
    """An open position or a pending order. Pending orders count as if filled."""

    instrument: Instrument
    risk: Decimal
    notional: Decimal
    margin: Decimal
    pending: bool = False


@dataclass(frozen=True)
class Portfolio:
    """All accounts combined, in one account currency."""

    equity: Decimal
    day_start_equity: Decimal
    week_start_equity: Decimal
    month_start_equity: Decimal
    peak_equity: Decimal
    exposures: tuple[Exposure, ...] = ()
    consecutive_losses: int = 0
    trades_today: int = 0
    losses_today: int = 0
    trades_this_month: int = 0
    last_loss_at: datetime | None = None


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    size: Decimal
    risk: Decimal
    notional: Decimal
    margin: Decimal
    reasons: tuple[str, ...] = ()
    # Breaches that must stop all new entries until a person resets them.
    halts: tuple[str, ...] = field(default=())


def loss_per_unit(
    entry: Decimal,
    stop: Decimal,
    instrument: Instrument,
    costs: Costs,
    quote_to_account: Decimal,
) -> Decimal:
    """Account-currency loss for size 1 when the stop is hit, every cost included."""
    distance = abs(entry - stop) + costs.spread + 2 * costs.slippage
    fees = (entry + stop) * costs.fee_rate
    per_unit = (distance + fees) * instrument.contract_size
    per_unit += costs.commission_per_unit + costs.expected_holding_cost_per_unit
    return per_unit * quote_to_account


def round_trip_cost(entry: Decimal, stop: Decimal, instrument: Instrument, costs: Costs) -> Decimal:
    """Every cost of opening and closing, as a price distance."""
    fees = (entry + stop) * costs.fee_rate + costs.commission_per_unit / instrument.contract_size
    return costs.spread + 2 * costs.slippage + fees


def _loss(start: Decimal, equity: Decimal) -> Decimal:
    return max(ZERO, (start - equity) / start) if start > 0 else Decimal(1)


class RiskEngine:
    def __init__(self, limits: RiskLimits) -> None:
        self.limits = limits

    def breaches(self, p: Portfolio) -> list[str]:
        """Account-level limits already hit, whatever the next trade looks like."""
        lim = self.limits
        found = []
        for name, start, limit in (
            ("daily loss", p.day_start_equity, lim.daily_loss),
            ("weekly loss", p.week_start_equity, lim.weekly_loss),
            ("monthly loss", p.month_start_equity, lim.monthly_loss),
            ("drawdown", p.peak_equity, lim.max_drawdown),
        ):
            loss = _loss(start, p.equity)
            if loss >= limit:
                found.append(f"{name} {loss:.2%} reached the {limit:.2%} limit")
        return found

    def halts(self, p: Portfolio) -> list[str]:
        """Breaches serious enough that only a person may allow trading again."""
        found = [b for b in self.breaches(p) if b.startswith("drawdown")]
        if p.consecutive_losses >= self.limits.max_consecutive_losses:
            found.append(f"{p.consecutive_losses} consecutive losses")
        return found

    def assess(
        self,
        setup: TradeSetup,
        instrument: Instrument,
        portfolio: Portfolio,
        costs: Costs,
        *,
        quote_to_account: Decimal,
        margin_rate: Decimal,
        correlations: Mapping[frozenset[str], Decimal] | None = None,
    ) -> RiskDecision:
        lim, p = self.limits, portfolio

        def refuse(*reasons: str, halts: tuple[str, ...] = ()) -> RiskDecision:
            return RiskDecision(False, ZERO, ZERO, ZERO, ZERO, reasons, halts)

        if setup.instrument_key != instrument.key:
            return refuse("setup and instrument do not match")
        if instrument.kind is ContractKind.SPOT and setup.side is Side.SELL:
            return refuse("a spot market cannot be sold short")
        if quote_to_account <= 0 or margin_rate <= 0:
            return refuse("conversion rate and margin rate must be positive")
        if p.equity <= 0:
            return refuse("no equity", halts=("no equity",))

        reasons = self.breaches(p)
        halts = tuple(self.halts(p))

        # A pending order may fill at any moment, so it uses up trade and position slots.
        pending = sum(e.pending for e in p.exposures)
        for count, limit, label in (
            (p.consecutive_losses, lim.max_consecutive_losses, "consecutive losses"),
            (p.trades_today + pending, lim.max_trades_per_day, "trades today"),
            (p.losses_today, lim.max_losses_per_day, "losses today"),
            (len(p.exposures), lim.max_open_positions, "open positions and orders"),
            (pending, lim.max_pending_orders, "pending orders"),
        ):
            if count >= limit:
                reasons.append(f"{label}: {count} of {limit}")
        monthly = lim.max_trades_per_month
        if monthly is not None and p.trades_this_month + pending >= monthly:
            reasons.append(f"trades this month: {p.trades_this_month + pending} of {monthly}")
        lost = p.last_loss_at
        if lim.new_setup_after_loss and lost is not None and setup.created_at <= lost:
            reasons.append("setup formed before the last loss")
        if reasons:
            return refuse(*reasons, halts=halts)

        per_unit = loss_per_unit(setup.entry, setup.stop_loss, instrument, costs, quote_to_account)
        size = self._round_down(p.equity * lim.risk_per_trade / per_unit, instrument)
        if instrument.max_size is not None:
            size = min(size, self._round_down(instrument.max_size, instrument))
        if size < instrument.min_size:
            needed = instrument.min_size * per_unit
            return refuse(
                f"smallest size {instrument.min_size} would risk {needed:.2f}, above the "
                f"{p.equity * lim.risk_per_trade:.2f} allowed"
            )

        risk = size * per_unit
        notional = size * instrument.contract_size * setup.entry * quote_to_account
        margin = notional * margin_rate

        open_risk = sum((e.risk for e in p.exposures), ZERO)
        if open_risk + risk > p.equity * lim.max_portfolio_risk:
            reasons.append("portfolio risk limit")

        # What if every open stop and this one are hit today?
        worst = p.equity - open_risk - risk
        if _loss(p.day_start_equity, worst) > lim.daily_loss:
            reasons.append("could breach the daily loss limit if all stops are hit")

        related = sum(
            (e.risk for e in p.exposures if self._correlated(instrument, e, correlations)), ZERO
        )
        if related + risk > p.equity * lim.max_correlated_risk:
            reasons.append("correlated risk limit")

        gross = sum((e.notional for e in p.exposures), ZERO)
        if gross + notional > p.equity * lim.max_leverage:
            reasons.append("leverage limit")

        klass = instrument.asset_class
        same = sum((e.notional for e in p.exposures if e.instrument.asset_class is klass), ZERO)
        if same + notional > p.equity * lim.max_class_leverage[klass]:
            reasons.append(f"{klass} exposure limit")

        used = sum((e.margin for e in p.exposures), ZERO)
        if p.equity - used - margin < p.equity * lim.min_free_margin:
            reasons.append("free margin limit")

        if reasons:
            return refuse(*reasons)
        return RiskDecision(True, size, risk, notional, margin)

    @staticmethod
    def _round_down(size: Decimal, instrument: Instrument) -> Decimal:
        steps = (size / instrument.size_step).to_integral_value(rounding=ROUND_DOWN)
        return steps * instrument.size_step

    def _correlated(
        self,
        instrument: Instrument,
        other: Exposure,
        correlations: Mapping[frozenset[str], Decimal] | None,
    ) -> bool:
        """Direction is ignored on purpose: hedges fail when correlations move."""
        if other.instrument.symbol == instrument.symbol:
            return True
        group = instrument.correlation_group
        if group is not None and group == other.instrument.correlation_group:
            return True
        pair = frozenset((instrument.key, other.instrument.key))
        return abs((correlations or {}).get(pair, ZERO)) >= self.limits.correlation_threshold
