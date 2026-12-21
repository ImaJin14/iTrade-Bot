from decimal import Decimal as D

import pytest
from conftest import FREE, T0, H, candle, instrument, limits, registry, setup, spec

from ats.backtest import run_backtest, summarise
from ats.execution import Order, OrderType
from ats.models import Side, Timeframe
from ats.paper import Overnight, PaperBroker
from ats.qualification import WAIVABLE, Check, Conditions, qualify
from ats.risk import Costs, RiskDecision
from ats.strategy import StrategyEngine, StrategyVerdict

KEY = "t:X"


def broker(costs=FREE, overnight=None, cash="10000"):
    inst = instrument("X", contract_size=D(1), tick_size=D("0.01"), size_step=D(1), min_size=D(1))
    return PaperBroker(
        cash=D(cash),
        instruments={KEY: inst},
        costs={KEY: costs},
        fx=lambda c, t: D(1),
        margin_rate={KEY: D("0.01")},
        overnight={KEY: overnight} if overnight else {},
    )


def order(side=Side.BUY, kind=OrderType.LIMIT, price="100", stop="95", target="115", **kw):
    return Order(
        client_id="a",
        instrument_key=KEY,
        side=side,
        type=kind,
        size=D(10),
        price=D(price),
        stop_loss=D(stop),
        take_profit=D(target),
        strategy_hash="x",
        created_at=T0,
        **kw,
    )


def play(b, o, *bars):
    b.submit(o)
    for i, bar in enumerate(bars):
        b.on_candle(KEY, candle(i, *bar))
    return b.closed


def test_long_target_and_equity():
    b = broker()
    (t,) = play(b, order(), (102, 103, 99, 101), (101, 116, 100, 115))
    assert (t.exit_reason, t.pnl, t.r_multiple) == ("take_profit", 150, 3)
    assert b.equity == 10150


def test_stop_wins_when_both_levels_are_in_one_candle():
    (t,) = play(broker(), order(), (102, 103, 99, 101), (101, 120, 90, 110))
    assert t.exit_reason == "stop_loss" and t.pnl == -50


def test_target_in_entry_candle_is_ignored():
    b = broker()
    assert play(b, order(), (102, 120, 99, 101)) == []
    assert "a" in b.positions


def test_gap_through_stop_fills_at_worse_open():
    (t,) = play(broker(), order(), (102, 103, 99, 101), (90, 92, 88, 91))
    assert t.exit == 90 and t.pnl == -100


def test_short_pays_spread_on_exit():
    costs = Costs(spread=D(1), slippage=D(0))
    o = order(Side.SELL, price="100", stop="105", target="85")
    # High of 104 bid is 105 ask, so the short is stopped although the chart never showed 105.
    (t,) = play(broker(costs), o, (99, 101, 98, 100), (100, 104, 99, 100))
    assert t.exit_reason == "stop_loss" and t.exit == 105


def test_buy_limit_needs_the_ask_to_reach_it():
    b = broker(Costs(spread=D(1), slippage=D(0)))
    play(b, order(), (102, 103, "99.5", 101))
    assert not b.positions


def test_costs_are_all_charged_once():
    costs = Costs(spread=D(0), slippage=D(1), commission_per_unit=D(2), fee_rate=D("0.001"))
    b = broker(costs)
    (t,) = play(b, order(kind=OrderType.MARKET), (100, 101, 99, 100), (100, 101, 94, 95))
    # Buy 101, stop 95 less 1 slippage = 94: -70. Fees 1.01 + 0.94, commission 20.
    assert t.pnl == D("-91.95") and t.costs == D("21.95")
    assert b.equity == D(10000) + t.pnl


def test_overnight_charged_once_per_rollover():
    b = broker(overnight=Overnight(long=D("0.5")))
    b.submit(order())
    for i in range(49):
        b.on_candle(KEY, candle(i, 101, 102, 99, 101))
    assert b.positions["a"].overnight == 10  # two rollovers, 10 units, 0.5 each


def test_order_expires():
    b = broker()
    play(b, order(expires_at=T0 + H), (102, 103, 101, 102), (102, 103, 90, 95))
    assert not b.positions and not b.orders


def test_portfolio_streak_and_acknowledge():
    b = broker()
    play(b, order(), (102, 103, 94, 95))
    assert b.portfolio().consecutive_losses == b.portfolio().losses_today == 1
    b.acknowledge_losses()
    assert b.portfolio().consecutive_losses == 0


def test_summary_leaves_undefined_statistics_empty():
    report = summarise([], [D(100), D(80), D(90)], "h")
    assert report.win_rate is report.profit_factor is report.expectancy_r is None
    assert report.max_drawdown == D("0.2")


def run(control, audit, bars, propose, b=None, lim=None, waived=WAIVABLE):
    return run_backtest(
        engine=StrategyEngine(spec(), registry(propose)),
        limits=lim or limits(),
        broker=b or broker(),
        control=control,
        audit=audit,
        instrument_key=KEY,
        candles=[candle(i, *bar) for i, bar in enumerate(bars)],
        timeframes=[Timeframe.H4],
        base=Timeframe.H1,
        waived=waived,
    )


def always(view, s, key):
    return setup("100", "95", "115", key=key, at=view.as_of)


def test_backtest_end_to_end(control, audit):
    seen = []

    def once(view, s, key):
        last = view.closed(Timeframe.H1)[-1]
        assert last.close_time == view.as_of
        assert all(c.close_time <= view.as_of for c in view.closed(Timeframe.H4))
        seen.append(view.as_of)
        return always(view, s, key) if len(seen) == 1 else None

    bars = [(101, 102, 90, 101), (101, 102, 99, 101), (101, 116, 100, 115), (115, 116, 114, 115)]
    report = run(control, audit, bars, once)
    # First candle dips to 90 before the decision; it must not fill the order.
    assert (report.trades, report.net_profit, report.win_rate) == (1, 300, 1)
    assert report.waived_checks == tuple(sorted(WAIVABLE))
    (accepted,) = audit.events("setup.accepted")
    assert accepted.payload["setup"]["strategy_hash"] == spec().content_hash
    assert audit.verify()


def test_backtest_rejects_unknown_conditions_without_waivers(control, audit):
    report = run(control, audit, [(101, 102, 99, 101)] * 3, always, waived=())
    assert report.trades == 0 and report.rejections["no_major_event: unknown"] == 3  # three setups


def test_backtest_halts_on_losing_streak(control, audit):
    lim = limits(
        max_consecutive_losses=2, max_losses_per_day=9, max_trades_per_day=9, daily_loss="0.06"
    )
    bars = [(101, 102, 94, 101)] * 12
    report = run(control, audit, bars, always, lim=lim)
    assert report.halted and "consecutive" in report.halted
    assert report.trades == 2 and report.longest_losing_streak == 2


def test_waivers_are_restricted():
    verdict = StrategyVerdict(True, {}, (), 1, 2)
    risk = RiskDecision(True, D(1), D(1), D(1), D(1))
    s = setup(h=spec().content_hash)
    good = Conditions(True, True, False, True, True)

    def q(cond=good, live=True, cost="0", **kw):
        return qualify(
            spec(), s, verdict, risk, D(cost), cond, max_cost_share=D("0.2"), live=live, **kw
        )

    result = q()
    assert result.accepted and result.heuristic_score == D("0.5") and len(result.checks) == 12
    assert not q(cost="0.002").accepted
    with pytest.raises(ValueError):
        q(waived=[Check.NEWS])
    with pytest.raises(ValueError):
        q(live=False, waived=[Check.REWARD])
