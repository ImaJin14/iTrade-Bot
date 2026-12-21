from datetime import UTC, datetime, timedelta

import pytest
from conftest import T0, H, candle

from ats.marketdata import DataError, MarketView, check_series, find_gaps, resample
from ats.models import Timeframe


def test_view_hides_candles_that_have_not_closed():
    series = {Timeframe.H1: [candle(i, 1, 2, 1, 1) for i in range(5)]}
    view = MarketView(series, T0 + 2 * H + timedelta(minutes=59))
    assert len(view.closed(Timeframe.H1)) == 2
    assert len(MarketView(series, T0 + 3 * H).closed(Timeframe.H1)) == 3


def test_view_count_returns_latest():
    series = {Timeframe.H1: [candle(i, i + 1, i + 1, i + 1, i + 1) for i in range(5)]}
    got = MarketView(series, T0 + 5 * H).closed(Timeframe.H1, 2)
    assert [int(c.close) for c in got] == [4, 5]


def test_view_rejects_naive_time_and_missing_timeframe():
    with pytest.raises(DataError):
        MarketView({}, datetime(2026, 1, 1))
    with pytest.raises(DataError):
        MarketView({}, T0).closed(Timeframe.D1)


def test_resample_values_and_drops_open_bucket():
    hours = [candle(i, 10 + i, 20 + i, 5 - i * 0.1, 11 + i) for i in range(6)]
    out = resample(hours, Timeframe.H4, now=T0 + 6 * H)
    assert len(out) == 1
    bar = out[0]
    assert (bar.open, bar.high, bar.close, bar.volume) == (10, 23, 14, 4)
    assert float(bar.low) == 4.7
    assert bar.close_time == T0 + 4 * H


def test_weekly_starts_monday_and_month_ends_correctly():
    days = [candle(i, 1, 1, 1, 1, timedelta(days=1)) for i in range(40)]
    now = T0 + timedelta(days=40)
    assert all(c.open_time.weekday() == 0 for c in resample(days, Timeframe.W1, now=now))
    january = resample(days, Timeframe.MN1, now=now)[0]
    assert january.close_time == datetime(2026, 2, 1, tzinfo=UTC)


def test_day_offset_moves_daily_boundary():
    hours = [candle(i, 1, 1, 1, 1) for i in range(48)]
    out = resample(hours, Timeframe.D1, now=T0 + 48 * H, day_offset=timedelta(hours=-2))
    assert {c.open_time.hour for c in out} == {22}


def test_bad_series_is_rejected_and_gaps_reported():
    a, b, d = candle(0, 1, 1, 1, 1), candle(1, 1, 1, 1, 1), candle(3, 1, 1, 1, 1)
    with pytest.raises(DataError):
        check_series([b, a])
    with pytest.raises(DataError):
        check_series([a, a])
    assert find_gaps([a, b, d]) == [(T0 + 2 * H, T0 + 3 * H)]
