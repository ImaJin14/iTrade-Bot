"""Closed-candle market data: look-ahead-safe views, resampling and gap detection."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta

from ats.models import FIXED_DURATIONS, Candle, Timeframe


class DataError(ValueError):
    pass


def check_series(candles: Sequence[Candle]) -> None:
    """Reject out-of-order, duplicate or overlapping candles instead of repairing them."""
    for previous, current in zip(candles, candles[1:], strict=False):
        if current.open_time < previous.close_time:
            raise DataError(f"overlapping or unordered candle at {current.open_time.isoformat()}")


def find_gaps(candles: Sequence[Candle]) -> list[tuple[datetime, datetime]]:
    """Missing stretches. Weekends are gaps in forex and normal; the caller decides."""
    return [
        (a.close_time, b.open_time)
        for a, b in zip(candles, candles[1:], strict=False)
        if b.open_time > a.close_time
    ]


class MarketView:
    """Everything knowable at one instant.

    Strategies only ever receive a view, so a candle that has not closed by
    ``as_of`` cannot be read by accident.
    """

    def __init__(self, series: Mapping[Timeframe, Sequence[Candle]], as_of: datetime) -> None:
        if as_of.tzinfo is None:
            raise DataError("as_of must be timezone-aware")
        self._series = series
        self.as_of = as_of

    @property
    def timeframes(self) -> frozenset[Timeframe]:
        return frozenset(self._series)

    def closed(self, timeframe: Timeframe, count: int | None = None) -> tuple[Candle, ...]:
        try:
            candles = self._series[timeframe]
        except KeyError:
            raise DataError(f"no {timeframe} data in this view") from None
        end = bisect_right(candles, self.as_of, key=lambda c: c.close_time)
        start = 0 if count is None else max(0, end - count)
        return tuple(candles[start:end])


def _bucket_start(moment: datetime, timeframe: Timeframe, offset: timedelta) -> datetime:
    local = moment.astimezone(UTC) - offset
    if timeframe is Timeframe.MN1:
        start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        # 1970-01-05 was a Monday, which aligns weekly buckets to Monday.
        epoch = datetime(1970, 1, 5, tzinfo=UTC)
        size = FIXED_DURATIONS[timeframe]
        start = epoch + ((local - epoch) // size) * size
    return start + offset


def _bucket_end(start: datetime, timeframe: Timeframe, offset: timedelta) -> datetime:
    if timeframe is not Timeframe.MN1:
        return start + FIXED_DURATIONS[timeframe]
    local = start - offset
    year, month = (local.year + 1, 1) if local.month == 12 else (local.year, local.month + 1)
    return local.replace(year=year, month=month) + offset


def resample(
    candles: Iterable[Candle],
    timeframe: Timeframe,
    *,
    now: datetime,
    day_offset: timedelta = timedelta(0),
) -> list[Candle]:
    """Build higher-timeframe candles and drop any bucket still open at ``now``.

    ``day_offset`` moves the daily boundary from 00:00 UTC. A New York close broker
    is 22:00 UTC in winter and 21:00 in summer, so the caller must pass the right
    offset for the period; it is not guessed here.
    """
    buckets: dict[datetime, list[Candle]] = {}
    source = list(candles)
    check_series(source)
    for candle in source:
        start = _bucket_start(candle.open_time, timeframe, day_offset)
        if candle.close_time > _bucket_end(start, timeframe, day_offset):
            raise DataError(f"source candles do not fit inside {timeframe}")
        buckets.setdefault(start, []).append(candle)
    result = []
    for start, group in buckets.items():
        end = _bucket_end(start, timeframe, day_offset)
        if end > now:
            continue
        result.append(
            Candle(
                open_time=start,
                close_time=end,
                open=group[0].open,
                high=max(c.high for c in group),
                low=min(c.low for c in group),
                close=group[-1].close,
                volume=sum((c.volume for c in group[1:]), group[0].volume),
            )
        )
    return result
