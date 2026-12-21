from datetime import UTC, datetime, timedelta

import pytest

from ats.ccxt_data import CcxtData
from ats.models import FIXED_DURATIONS, Timeframe

ccxt = pytest.importorskip("ccxt")


class Client:
    precisionMode = ccxt.TICK_SIZE

    def __init__(self, **market):
        self.data = (
            dict(
                type="spot",
                quote="USD",
                contract=False,
                contractSize=None,
                inverse=None,
                limits={"amount": {"min": 0.0001, "max": None}},
                precision={"amount": 1e-08, "price": 0.1},
            )
            | market
        )

    def load_markets(self): ...

    def market(self, symbol):
        return self.data

    def fetch_ohlcv(self, symbol, timeframe, since, limit):
        step = 3_600_000
        first = -(-since // step) * step
        now = int(datetime.now(UTC).timestamp() * 1000)
        return [[t, 10, 12, 9, 11, 5] for t in range(first, now, step)][:20]


def test_paging_and_open_candle_is_dropped():
    since = datetime.now(UTC) - timedelta(hours=50)
    got = CcxtData("fake", Client()).candles("BTC/USD", Timeframe.H1, since)
    assert len(got) in (49, 50)
    assert got[-1].close_time <= datetime.now(UTC)


def test_instrument_terms_and_missing_terms():
    inst = CcxtData("fake", Client()).instrument("BTC/USD")
    assert inst.contract_size == 1 and str(inst.min_size) == "0.0001"
    with pytest.raises(ValueError, match="min"):
        CcxtData("fake", Client(limits={"amount": {"min": None}})).instrument("BTC/USD")
    with pytest.raises(ValueError, match="inverse"):
        CcxtData("fake", Client(inverse=True)).instrument("BTC/USD")


@pytest.mark.network
def test_real_exchange():
    data = CcxtData("kraken")
    inst = data.instrument("BTC/USD")
    assert inst.min_size > 0 and inst.tick_size > 0
    since = datetime.now(UTC) - timedelta(days=5)
    got = data.candles("BTC/USD", Timeframe.H1, since)
    assert len(got) > 100
    assert all(c.close_time - c.open_time == FIXED_DURATIONS[Timeframe.H1] for c in got)
    assert datetime.now(UTC) - got[-1].close_time < timedelta(hours=2)
