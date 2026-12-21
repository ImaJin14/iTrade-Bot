import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from conftest import setup
from fake_mt5 import FakeMt5

from ats.execution import Order, OrderStatus, OrderType, VenueRejected, client_order_id
from ats.models import AssetClass, ContractKind, Side, Timeframe
from ats.mt5 import FRAMES, Mt5Demo, Mt5Error
from ats.risk import Costs

KEY = "mt5-demo:EURUSD"
S = setup(key=KEY)
ID = client_order_id(S)


@pytest.fixture
def rig():
    api = FakeMt5()
    demo = Mt5Demo(api, ":memory:", server_timezone="Europe/Athens")
    costs = Costs(spread=D("0.0001"), slippage=D(0))
    demo.add_market("EURUSD", AssetClass.FOREX, ContractKind.CFD, costs)
    return api, demo


def order(**kw):
    base = dict(client_id=ID, instrument_key=KEY, side=Side.BUY, type=OrderType.LIMIT,
                size=D("0.1"), price=D("1.100004"), stop_loss=D("1.095"), take_profit=D("1.115"),
                strategy_hash="x", created_at=S.created_at)  # fmt: skip
    return Order(**base | kw)


def test_real_accounts_are_refused_at_start_and_before_each_order(rig):
    api, demo = rig
    api.mode = FakeMt5.ACCOUNT_TRADE_MODE_REAL
    with pytest.raises(Mt5Error, match="not a demo"):
        Mt5Demo(api, ":memory:", server_timezone="UTC")
    for action in (lambda: demo.submit(order()), demo.snapshot, lambda: demo.close_position(ID)):
        with pytest.raises(Mt5Error, match="not a demo"):
            action()
    assert api.requests == []


def test_contract_terms_and_rates_come_from_the_broker(rig):
    _, demo = rig
    market = demo.markets[KEY]
    assert market.instrument.contract_size == 100000 and market.quote_to_account == 1
    assert market.costs.spread == D("0.0002")  # wider than planned, so the live one is used
    assert round(1 / market.margin_rate) == 30
    with pytest.raises(Mt5Error, match="no symbol"):
        demo.add_market("NOPE", AssetClass.INDEX, ContractKind.CFD, market.costs)


def test_server_clock_is_converted(rig):
    api, demo = rig
    wall = datetime(2026, 1, 5, 12, tzinfo=UTC)  # 12:00 on the broker's clock is 10:00 UTC
    for i in range(2):
        stamp = (wall + timedelta(hours=i)).timestamp()
        api.rates.append(dict(time=stamp, open=1.1, high=1.2, low=1.0, close=1.1, tick_volume=5))
    start = datetime(2026, 1, 5, 9, tzinfo=UTC)
    got = demo.candles("EURUSD", Timeframe.H1, start, datetime(2026, 1, 5, 11, 30, tzinfo=UTC))
    assert [c.open_time.hour for c in got] == [10]  # the 11:00 candle is still open


def test_order_life_cycle(rig):
    api, demo = rig
    expires = datetime(2026, 1, 5, 10, tzinfo=UTC)
    assert demo.submit(order(expires_at=expires)).status is OrderStatus.WORKING
    request = api.requests[0]
    assert request["price"] == 1.1 and request["sl"] == 1.095
    assert datetime.fromtimestamp(request["expiration"], UTC).hour == 12
    exposure = demo.snapshot().exposures[ID]
    assert exposure.pending and exposure.risk == 50
    api.fill(datetime.now(UTC).timestamp())
    assert demo.lookup(ID).status is OrderStatus.FILLED
    assert not demo.snapshot().exposures[ID].pending
    demo.close_position(ID)
    (closed,) = demo.snapshot().closed
    assert closed.client_id == ID and closed.pnl == 24  # 30 less two lots of swap and commission


def test_cancel_and_never_placed(rig):
    _, demo = rig
    assert demo.lookup(ID) is None
    demo.submit(order())
    assert demo.cancel(ID).status is OrderStatus.CANCELLED


def test_refused_is_final_but_silence_is_unknown(rig):
    api, demo = rig
    api.retcode = 10016
    with pytest.raises(VenueRejected):
        demo.submit(order())
    for api.retcode, api.silent in ((10012, False), (None, True)):
        with pytest.raises(Mt5Error):
            demo.submit(order())
    api.retcode, api.silent, api.connected = None, False, False
    with pytest.raises(Mt5Error, match="not connected"):
        demo.lookup(ID)
    api.connected, api.down = True, True
    with pytest.raises(Mt5Error):
        demo.snapshot()


def test_trades_made_by_hand_count_and_no_stop_means_full_risk(rig):
    api, demo = rig
    demo.submit(order())
    api.orders[0].magic = 0
    api.orders[0].sl = 0.0
    ((name, exposure),) = demo.snapshot().exposures.items()
    assert name.startswith("manual-") and exposure.risk == exposure.notional
    api.orders[0].symbol = "XAUUSD"
    with pytest.raises(Mt5Error, match="not in the settings"):
        demo.snapshot()


def test_real_package_has_every_name_we_use():
    """Runs on Windows, where the official package exists. No terminal is needed."""
    real = pytest.importorskip("MetaTrader5")
    source = (Path(__file__).parents[1] / "src/ats/mt5.py").read_text(encoding="utf-8")
    names = set(re.findall(r"(?:self\._api|\bapi)\.([A-Za-z_0-9]+)", source))
    names |= {f"TIMEFRAME_{frame}" for frame in FRAMES.values()}
    assert len(names) > 30
    assert sorted(n for n in names if not hasattr(real, n)) == []
    fake = {n: getattr(FakeMt5, n) for n in names if n.isupper() and hasattr(FakeMt5, n)}
    assert {n: getattr(real, n) for n in fake} == fake
