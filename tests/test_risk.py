from decimal import Decimal as D
from pathlib import Path

import pytest
from conftest import FREE, T0, H, instrument, limits, setup
from hypothesis import given
from hypothesis import strategies as st

from ats.models import AssetClass, Side
from ats.risk import Costs, Exposure, Portfolio, RiskEngine, load_limits


def folio(equity="10000", **kw):
    e = D(equity)
    base = dict(
        equity=e, day_start_equity=e, week_start_equity=e, month_start_equity=e, peak_equity=e
    )
    return Portfolio(**{**base, **kw})


def assess(s=None, inst=None, p=None, costs=FREE, lim=None, fx="1", margin="0.01", **kw):
    return RiskEngine(lim or limits()).assess(
        s or setup(),
        inst or instrument(),
        p or folio(),
        costs,
        quote_to_account=D(fx),
        margin_rate=D(margin),
        **kw,
    )


def held(inst, risk="100", notional="1000", margin="10", pending=False):
    return Exposure(inst, D(risk), D(notional), D(margin), pending)


def test_forex_size_by_hand():
    # 1% of 10,000 = 100. 50 pips on 100,000 units = 500 per lot. 100/500 = 0.20 lots.
    decision = assess()
    assert decision.approved and decision.size == D("0.20") and decision.risk == D("100")


def test_yen_quote_is_converted():
    s = setup("150", "149.5", "151.5", key="t:USDJPY")
    # 0.5 * 100,000 = 50,000 JPY per lot, at 0.0066 = 330 USD. 100/330 = 0.303
    decision = assess(s, instrument("USDJPY", quote_currency="JPY"), fx="0.0066")
    assert decision.size == D("0.30")


def test_costs_shrink_size():
    costs = Costs(spread=D("0.0002"), slippage=D("0.0001"), commission_per_unit=D(7))
    # per lot: (0.0050 + 0.0002 + 0.0002) * 100,000 + 7 = 547 -> 0.18
    assert assess(costs=costs).size == D("0.18")


def test_small_account_is_refused_not_rounded_up():
    gold = instrument("XAUUSD", AssetClass.GOLD, contract_size=D(100), tick_size=D("0.01"))
    s = setup("4000", "3990", "4030", key="t:XAUUSD")
    decision = assess(s, gold, folio("500"))
    assert not decision.approved and decision.size == 0
    assert "smallest size 0.01 would risk 10.00, above the 5.00 allowed" in decision.reasons


@pytest.mark.parametrize(
    ("kw", "text"),
    [
        (dict(day_start_equity=D(10310)), "daily loss"),
        (dict(week_start_equity=D(10700)), "weekly loss"),
        (dict(month_start_equity=D(11200)), "monthly loss"),
        (dict(peak_equity=D(12000)), "drawdown"),
        (dict(consecutive_losses=4), "consecutive"),
        (dict(trades_today=3), "trades today"),
        (dict(losses_today=2), "losses today"),
    ],
)
def test_account_limits_refuse(kw, text):
    decision = assess(p=folio(**kw))
    assert not decision.approved and any(text in r for r in decision.reasons)


def test_only_drawdown_and_streak_halt():
    engine = RiskEngine(limits())
    assert engine.halts(folio(day_start_equity=D(20000))) == []
    assert engine.halts(folio(peak_equity=D(20000)))
    assert engine.halts(folio(consecutive_losses=4))


def test_monthly_cap_counts_pending():
    p = folio(trades_this_month=3, exposures=(held(instrument("A"), pending=True),))
    assert any(
        "this month: 4 of 4" in r for r in assess(p=p, lim=limits(max_trades_per_month=4)).reasons
    )


def test_portfolio_and_daily_worst_case():
    others = (held(instrument("A"), "150"), held(instrument("B"), "149"))
    reasons = assess(p=folio(exposures=others)).reasons
    assert "portfolio risk limit" in reasons
    assert "could breach the daily loss limit if all stops are hit" in reasons


def test_correlation_by_group_matrix_and_symbol_on_other_venue():
    mine = instrument(group="usd")
    for other, kw in (
        (instrument("GBPUSD", group="usd"), {}),
        (instrument("EURUSD", venue="other"), {}),
        (instrument("Z"), {"correlations": {frozenset(("t:EURUSD", "t:Z")): D("-0.9")}}),
    ):
        p = folio(exposures=(held(other, "101"),))
        assert "correlated risk limit" in assess(inst=mine, p=p, **kw).reasons
    p = folio(exposures=(held(instrument("Z"), "101"),))
    assert assess(inst=mine, p=p).approved


def test_leverage_class_and_margin_limits():
    assert "leverage limit" in assess(lim=limits(max_leverage="2")).reasons
    cls = {k: "30" for k in AssetClass} | {AssetClass.FOREX: "1"}
    assert "forex exposure limit" in assess(lim=limits(max_class_leverage=cls)).reasons
    assert "free margin limit" in assess(margin="0.5").reasons


def test_limits_validation_and_shipped_file():
    with pytest.raises(ValueError):
        limits(risk_per_trade="0.05")  # larger than the daily limit
    shipped = load_limits(Path(__file__).parents[1] / "config/risk.yaml")
    assert shipped.owner_confirmed is False


@given(
    equity=st.decimals("100", "1000000", places=2),
    stop=st.decimals("0.0005", "0.05", places=5),
    spread=st.decimals("0", "0.001", places=5),
    side=st.sampled_from(Side),
)
def test_approved_risk_never_exceeds_budget(equity, stop, spread, side):
    entry = D("1.1")
    s = setup(str(entry), str(entry - side.sign * stop), str(entry + side.sign * stop * 3), side)
    costs = Costs(spread=spread, slippage=D(0))
    decision = assess(s, p=folio(str(equity)), costs=costs)
    assert decision.risk <= equity * D("0.01")
    assert decision.size % D("0.01") == 0
    assert decision.approved == (decision.size > 0)


def test_after_a_loss_only_a_new_setup_counts():
    p = folio(last_loss_at=T0)
    assert "setup formed before the last loss" in assess(p=p).reasons
    assert assess(setup(at=T0 + H), p=p).approved
    assert assess(p=p, lim=limits(new_setup_after_loss=False)).approved
