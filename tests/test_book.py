import threading
from datetime import timedelta
from decimal import Decimal as D

import pytest
from conftest import FREE, T0, H, instrument, limits, setup

from ats.book import RiskBook, Snapshot, StaleBook, TradeResult
from ats.risk import Exposure, RiskEngine

AGE = timedelta(minutes=5)


def held(risk, symbol="A", pending=False):
    return Exposure(instrument(symbol), D(risk), D(1000), D(10), pending)


def asker(venue, lim=None, **kw):
    inst = instrument(venue=venue)
    s = setup(key=inst.key, at=T0, **kw)

    def ask(portfolio):
        return RiskEngine(lim or limits()).assess(
            s, inst, portfolio, FREE, quote_to_account=D(1), margin_rate=D("0.01")
        )

    return inst, ask


@pytest.fixture
def path(tmp_path):
    return tmp_path / "risk.db"


def test_limits_cover_all_accounts_together(path):
    book = RiskBook(path, max_age=AGE)
    book.update("one", Snapshot(D(5000), {"x": held(150)}), T0)
    book.update("two", Snapshot(D(5000), {"y": held(140, "B")}), T0)
    p = book.portfolio(T0)
    assert p.equity == 10000 and len(p.exposures) == 2
    # Each account alone would allow this; 150 + 140 + 100 is above 3% of the total.
    inst, ask = asker("two")
    assert "portfolio risk limit" in book.reserve("two", "new", inst, ask, T0).reasons


def test_same_market_on_two_brokers_is_one_risk(path):
    book = RiskBook(path, max_age=AGE)
    book.update("one", Snapshot(D(5000), {"x": held(120, "EURUSD")}), T0)
    book.update("two", Snapshot(D(5000), {}), T0)
    inst, ask = asker("two")
    assert "correlated risk limit" in book.reserve("two", "n", inst, ask, T0).reasons


def test_two_engines_racing_cannot_both_take_the_last_slot(path):
    RiskBook(path, max_age=AGE).update("one", Snapshot(D(10000), {}), T0)
    lim = limits(max_open_positions=1)
    barrier, approved = threading.Barrier(8), []

    def engine(number):
        book = RiskBook(path, max_age=AGE)
        inst, ask = asker("one", lim)
        barrier.wait()
        approved.append(book.reserve("one", f"id{number}", inst, ask, T0).approved)
        book.close()

    threads = [threading.Thread(target=engine, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(approved) == 8 and sum(approved) == 1


def test_reservation_survives_until_the_venue_shows_the_order(path):
    book = RiskBook(path, max_age=AGE)
    book.update("one", Snapshot(D(10000), {}), T0)
    inst, ask = asker("one")
    assert book.reserve("one", "id", inst, ask, T0).approved
    book.update("one", Snapshot(D(10000), {}), T0)
    assert len(book.portfolio(T0).exposures) == 1 and book.reserved("one") == ["id"]
    book.update("one", Snapshot(D(10000), {"id": held(100, pending=True)}), T0)
    assert book.reserved("one") == [] and len(book.portfolio(T0).exposures) == 1
    book.update("one", Snapshot(D(10000), {}), T0)
    assert book.portfolio(T0).exposures == ()


def test_silent_venue_blocks_everything(path):
    book = RiskBook(path, max_age=AGE)
    with pytest.raises(StaleBook):
        book.portfolio(T0)
    book.update("one", Snapshot(D(1), {}), T0)
    book.update("two", Snapshot(D(1), {}), T0 + AGE)
    with pytest.raises(StaleBook, match="one"):
        book.portfolio(T0 + AGE + timedelta(seconds=1))


def test_period_starts_peak_and_streak(path):
    book = RiskBook(path, max_age=timedelta(days=9))
    book.update("one", Snapshot(D(1000), {}), T0)
    lost = TradeResult("a", T0, T0 + H, D(-50))
    lost_too = TradeResult("b", T0 + H, T0 + 2 * H, D(-50))
    book.update("one", Snapshot(D(900), {}, [lost, lost_too]), T0 + 2 * H)
    p = book.portfolio(T0 + 2 * H)
    assert (p.day_start_equity, p.peak_equity, p.losses_today, p.trades_today) == (1000, 1000, 2, 2)
    assert p.consecutive_losses == 2 and p.last_loss_at == T0 + 2 * H
    book.acknowledge_losses(T0 + 2 * H)
    tomorrow = T0 + timedelta(days=1)
    book.update("one", Snapshot(D(900), {}, [lost, lost_too]), tomorrow)
    p = book.portfolio(tomorrow)
    assert (p.day_start_equity, p.week_start_equity, p.losses_today) == (900, 1000, 0)
    assert p.consecutive_losses == 0


def test_adding_an_account_is_not_profit_and_currency_is_converted(path):
    book = RiskBook(path, max_age=AGE)
    book.update("one", Snapshot(D(1000), {}), T0)
    book.update("two", Snapshot(D(1000), {"x": held(100)}), T0, rate=D("1.5"))
    p = book.portfolio(T0)
    assert p.equity == p.day_start_equity == p.peak_equity == 2500
    assert p.exposures[0].risk == 150
