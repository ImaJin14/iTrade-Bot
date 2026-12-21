from datetime import timedelta
from decimal import Decimal as D

import pytest
from conftest import T0, H, setup

from ats.execution import (
    ExecutionError,
    OrderManager,
    OrderStatus,
    VenueRejected,
    VenueReport,
    client_order_id,
)
from ats.risk import RiskDecision

OK = RiskDecision(True, D("0.1"), D(50), D(11000), D(110))


class FakeVenue:
    def __init__(self, name="fake", is_live=False):
        self.name, self.is_live = name, is_live
        self.book, self.sent, self.submit_error, self.lookup_error = {}, [], None, None
        self.place_despite_error = False

    def submit(self, order):
        self.sent.append(order.client_id)
        if self.submit_error is None or self.place_despite_error:
            self.book[order.client_id] = VenueReport(OrderStatus.WORKING)
        if self.submit_error:
            raise self.submit_error
        return self.book[order.client_id]

    def cancel(self, client_id):
        self.book[client_id] = VenueReport(OrderStatus.CANCELLED)
        return self.book[client_id]

    def lookup(self, client_id):
        if self.lookup_error:
            raise self.lookup_error
        return self.book.get(client_id)


@pytest.fixture
def rig(tmp_path, control, audit):
    venue, now = FakeVenue(), [T0]

    def make():
        return OrderManager(tmp_path / "o.db", venue, control, audit, clock=lambda: now[0])

    return venue, now, make


def test_same_setup_sends_once_even_after_restart(rig):
    venue, _, make = rig
    assert make().submit(setup(), OK) is OrderStatus.WORKING
    assert make().submit(setup(), OK) is OrderStatus.WORKING
    assert len(venue.sent) == 1


def test_timeout_blocks_replacement_until_venue_answers(rig):
    venue, _, make = rig
    venue.submit_error, venue.place_despite_error = TimeoutError(), True
    manager = make()
    assert manager.submit(setup(), OK) is OrderStatus.UNKNOWN
    later = setup(at=T0 + H)
    with pytest.raises(ExecutionError, match="unresolved"):
        manager.submit(later, OK)
    venue.lookup_error = ConnectionError()
    assert set(make().reconcile().values()) == {OrderStatus.UNKNOWN}
    venue.lookup_error = venue.submit_error = None
    assert set(make().reconcile().values()) == {OrderStatus.WORKING}
    assert manager.submit(later, OK) is OrderStatus.WORKING
    assert len(venue.sent) == 2  # reconcile itself never sends


def test_not_found_is_only_trusted_after_settle_time(rig):
    venue, now, make = rig
    venue.submit_error = TimeoutError()
    manager = make()
    manager.submit(setup(), OK)
    assert set(manager.reconcile().values()) == {OrderStatus.UNKNOWN}
    now[0] = T0 + timedelta(seconds=61)
    assert set(manager.reconcile().values()) == {OrderStatus.REJECTED}


def test_crash_between_store_and_send_is_recovered(rig):
    venue, now, make = rig
    venue.submit_error = KeyboardInterrupt()  # process dies mid-send
    with pytest.raises(KeyboardInterrupt):
        make().submit(setup(), OK)
    restarted = make()
    assert restarted.unresolved("t:EURUSD") == [client_order_id(setup())]
    now[0] = T0 + H
    assert set(restarted.reconcile().values()) == {OrderStatus.REJECTED}


def test_refusals(rig, control):
    venue, _, make = rig
    manager = make()
    with pytest.raises(ExecutionError, match="did not approve"):
        manager.submit(setup(), RiskDecision(False, D(0), D(0), D(0), D(0)))
    venue.submit_error = VenueRejected("bad size")
    assert manager.submit(setup(), OK) is OrderStatus.REJECTED
    venue.submit_error = None
    open_order = setup(at=T0 + H)
    manager.submit(open_order, OK)
    control.pause("me")
    with pytest.raises(ExecutionError, match="paused"):
        manager.submit(setup(at=T0 + 2 * H), OK)
    assert manager.cancel_all_pending() == {client_order_id(open_order): OrderStatus.CANCELLED}


def test_live_venue_is_unusable_in_paper_mode(control, audit):
    venue = FakeVenue("broker", is_live=True)
    with pytest.raises(ExecutionError, match="not usable in paper"):
        OrderManager(":memory:", venue, control, audit).submit(setup(), OK)
    assert venue.sent == []


def test_supervised_live_needs_approval(audit):
    from test_control_audit import build

    from ats.control import CONFIRMATIONS, Gate, Mode

    control = build(":memory:", audit)
    for gate in Gate:
        control.record_evidence(gate, "r", "me")
    control.set_mode(Mode.SUPERVISED_LIVE, "me", CONFIRMATIONS[Mode.SUPERVISED_LIVE])
    venue = FakeVenue("broker", is_live=True)
    manager = OrderManager(":memory:", venue, control, audit)
    with pytest.raises(ExecutionError, match="manual approval"):
        manager.submit(setup(), OK)
    assert manager.submit(setup(), OK, approved_by="owner") is OrderStatus.WORKING
