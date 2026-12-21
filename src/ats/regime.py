"""Describe the current market from closed candles. A description, never a signal."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from ats.models import Candle


class Trend(StrEnum):
    UP = "up"
    DOWN = "down"
    SIDEWAYS = "sideways"


class Volatility(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    ABNORMAL = "abnormal"


@dataclass(frozen=True)
class Regime:
    trend: Trend
    volatility: Volatility
    adx: float
    volatility_rank: float  # share of the look-back that was calmer, 0 to 1

    @property
    def label(self) -> str:
        return f"{self.trend}, {self.volatility} volatility"


def _true_ranges(candles: Sequence[Candle]) -> list[float]:
    return [
        float(max(c.high, p.close) - min(c.low, p.close))
        for p, c in zip(candles, candles[1:], strict=False)
    ]


def _smooth(values: Sequence[float], period: int) -> list[float]:
    """Wilder smoothing, starting from a plain average."""
    current = sum(values[:period]) / period
    out = [current]
    for value in values[period:]:
        current += (value - current) / period
        out.append(current)
    return out


def directional_index(candles: Sequence[Candle], period: int = 14) -> tuple[float, float, float]:
    """ADX, +DI and -DI."""
    plus, minus = [], []
    for p, c in zip(candles, candles[1:], strict=False):
        up, down = float(c.high - p.high), float(p.low - c.low)
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
    ranges = _smooth(_true_ranges(candles), period)
    pairs = [
        (100 * a / r, 100 * b / r) if r else (0.0, 0.0)
        for a, b, r in zip(_smooth(plus, period), _smooth(minus, period), ranges, strict=True)
    ]
    dx = [100 * abs(a - b) / (a + b) if a + b else 0.0 for a, b in pairs]
    return _smooth(dx, period)[-1], *pairs[-1]


def classify(candles: Sequence[Candle], period: int = 14, lookback: int = 200) -> Regime | None:
    """None when there is not enough history. ADX of 25 is the conventional trend level."""
    if len(candles) < lookback + period + 1:
        return None
    window = candles[-(lookback + period + 1) :]
    adx, plus, minus = directional_index(window, period)
    trend = Trend.SIDEWAYS if adx < 25 else Trend.UP if plus > minus else Trend.DOWN
    relative = [
        a / float(c.close)
        for a, c in zip(_smooth(_true_ranges(window), period), window[period:], strict=True)
    ]
    now, past = relative[-1], relative[:-1]
    rank = sum(v < now for v in past) / len(past)
    typical = sorted(past)[len(past) // 2]
    last = float(Decimal(window[-1].high - window[-1].low)) / float(window[-1].close)
    if typical and (now > 3 * typical or last > 6 * typical):
        volatility = Volatility.ABNORMAL
    elif rank >= 0.9:
        volatility = Volatility.HIGH
    elif rank <= 0.1:
        volatility = Volatility.LOW
    else:
        volatility = Volatility.NORMAL
    return Regime(trend, volatility, round(adx, 1), round(rank, 2))
