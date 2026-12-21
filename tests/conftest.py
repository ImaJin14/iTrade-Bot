from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from ats.audit import AuditLog
from ats.control import Mode, SystemControl
from ats.models import AssetClass, Candle, ContractKind, Instrument, Side, TradeSetup
from ats.risk import Costs, RiskLimits
from ats.strategy import Registry, Rule, RuleResult, StrategySpec

T0 = datetime(2026, 1, 5, tzinfo=UTC)  # a Monday
H = timedelta(hours=1)


def candle(i: int, o, h, low, c, size: timedelta = H, start: datetime = T0) -> Candle:
    opened = start + i * size
    return Candle(
        open_time=opened,
        close_time=opened + size,
        open=D(str(o)),
        high=D(str(h)),
        low=D(str(low)),
        close=D(str(c)),
        volume=D(1),
    )


def instrument(symbol="EURUSD", klass=AssetClass.FOREX, group=None, **kw) -> Instrument:
    terms = dict(
        venue="t",
        symbol=symbol,
        asset_class=klass,
        kind=ContractKind.CFD,
        quote_currency="USD",
        contract_size=D(100000),
        tick_size=D("0.00001"),
        size_step=D("0.01"),
        min_size=D("0.01"),
        correlation_group=group,
    )
    return Instrument(**{**terms, **kw})


def limits(**kw) -> RiskLimits:
    base = dict(
        risk_per_trade="0.01",
        daily_loss="0.03",
        weekly_loss="0.06",
        monthly_loss="0.10",
        max_drawdown="0.15",
        max_portfolio_risk="0.03",
        max_correlated_risk="0.02",
        max_leverage="30",
        max_class_leverage={k: "30" for k in AssetClass},
        min_free_margin="0.2",
        max_open_positions=3,
        max_pending_orders=2,
        max_consecutive_losses=4,
        max_trades_per_day=3,
        max_losses_per_day=2,
    )
    return RiskLimits.model_validate({**base, **kw})


def setup(entry="1.1", stop="1.095", target="1.115", side=Side.BUY, key="t:EURUSD", at=T0, h="x"):
    return TradeSetup(
        instrument_key=key,
        side=side,
        entry=D(entry),
        stop_loss=D(stop),
        take_profit=D(target),
        created_at=at,
        strategy_id="s",
        strategy_version="1",
        strategy_hash=h,
    )


def spec(**kw) -> StrategySpec:
    """A complete spec for testing machinery. Its rules are test fixtures, not a strategy."""
    text = {
        n: "test"
        for n in (
            "trend_definition",
            "market_structure_definition",
            "entry_rules",
            "exit_rules",
            "stop_loss_rule",
            "take_profit_rule",
            "invalidation_rule",
            "setup_cancellation_rule",
            "reentry_rule",
            "max_trades",
        )
    }
    base = dict(
        id="fixture",
        version="1",
        owner_approved=True,
        trend_timeframes=["4h"],
        entry_timeframe="1h",
        order_lifetime_minutes=600,
        minimum_reward_to_risk="2",
        sessions=["any"],
        instruments=["EURUSD"],
        proposer="p",
        mandatory=[Rule(id="m1", description="", evaluator="yes")],
        **text,
    )
    return StrategySpec.model_validate({**base, **kw})


def registry(proposer=lambda view, spec, key: None) -> Registry:
    def boom(view, setup, params):
        raise RuntimeError("bad rule")

    return Registry(
        evaluators={
            "yes": lambda v, s, p: RuleResult(True, "ok"),
            "no": lambda v, s, p: RuleResult(False, "nope"),
            "boom": boom,
        },
        proposers={"p": proposer},
    )


FREE = Costs(spread=D(0), slippage=D(0))


@pytest.fixture
def audit():
    return AuditLog(":memory:")


@pytest.fixture
def control(audit):
    system = SystemControl(":memory:", audit, spec(), limits(), code="v1")
    system.set_mode(Mode.PAPER, "test")
    return system
