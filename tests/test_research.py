import random
from datetime import timedelta
from decimal import Decimal as D

import pytest
from conftest import T0, H, candle

from ats.cli import main
from ats.market import load_candles, read_mt5_export, weekday_gaps
from ats.models import Timeframe
from ats.regime import Trend, Volatility, classify
from ats.research import Sample, average, walk_forward


def chart(moves, size=1.0):
    price, out = 1000.0, []
    for i, move in enumerate(moves):
        end = price + move
        out.append(candle(i, *(round(v, 4) for v in (price, max(price, end) + size,
                                                     min(price, end) - size, end))))  # fmt: skip
        price = end
    return out


def test_regimes():
    rng = random.Random(1)
    assert classify(chart([1] * 50)) is None
    noise = [rng.uniform(-2, 2) for _ in range(300)]
    assert classify(chart([2] * 300)).trend is Trend.UP
    assert classify(chart([-2] * 300)).trend is Trend.DOWN
    assert classify(chart([1, -1] * 150)).trend is Trend.SIDEWAYS
    calm = classify(chart(noise))
    assert calm.volatility in (Volatility.NORMAL, Volatility.LOW, Volatility.HIGH)
    assert classify(chart([*noise, 60])).volatility is Volatility.ABNORMAL


def sample(day, r, regime="a"):
    opened = T0 + timedelta(days=day)
    return Sample(opened, opened + H, r, regime)


def test_average_range():
    assert average([]).mean is None and average([1, 2]).low is None
    got = average([1, -1] * 50)
    assert got.mean == 0 and got.high == pytest.approx(0.201, abs=0.001)


def test_filter_is_chosen_from_the_past_only():
    # "bad" only starts losing in the last period, so nothing could have known.
    trades = [sample(d, 1, "bad") for d in range(20)] + [
        sample(d, -1, "bad") for d in range(20, 30)
    ]
    report = walk_forward(trades, T0, T0 + timedelta(days=30), 2)
    assert [f.avoided for f in report.folds] == [(), ()]
    trades = [sample(d, -1, "bad") for d in range(30)]
    report = walk_forward(trades, T0, T0 + timedelta(days=30), 2)
    assert report.folds[0].avoided == ("bad",) and report.adaptive.count == 0


def test_verdicts():
    end = T0 + timedelta(days=400)

    def verdict(trades):
        return walk_forward(trades, T0, end, 3).verdict

    assert "NOT ENOUGH DATA" in verdict([sample(d, 1) for d in range(100)])
    rng = random.Random(2)
    luck = [sample(d, rng.choice([-1, 1])) for d in range(400)]
    assert "could be luck" in verdict(luck) and "leave the adaptive filter out" in verdict(luck)
    mixed = [sample(d, *((1.0, "a") if d % 3 else (-0.9 - d % 2 / 10, "b"))) for d in range(400)]
    assert "keep the adaptive filter" in verdict(mixed)


HEAD = "<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_metatrader_export(tmp_path, encoding, capsys):
    rows = [("2026.03.27", "22:00:00"), ("2026.03.27", "23:00:00"),  # Friday, UTC+2
            ("2026.03.30", "00:00:00"), ("2026.03.30", "03:00:00")]  # Monday, UTC+3  # fmt: skip
    text = HEAD + "".join(f"{d}\t{t}\t1.1\t1.2\t1.0\t1.15\t9\t0\t2\n" for d, t in rows)
    source, out = tmp_path / "e.csv", tmp_path / "o.csv"
    source.write_text(text, encoding=encoding)
    run = ["import-mt5", str(source), "1h", "--server-timezone", "Europe/Athens", "--out", str(out)]
    assert main(run) == 0
    assert "1 gaps outside weekends" in capsys.readouterr().out
    got = load_candles(out)
    assert [c.open_time.hour for c in got] == [20, 21, 21, 0] and got[0].close == D("1.15")
    assert len(weekday_gaps(got)) == 1
    with pytest.raises(ValueError, match="shorter"):
        read_mt5_export(source, Timeframe.H4, "Europe/Athens")
    source.write_text("a,b\n1,2")
    with pytest.raises(ValueError, match="not a MetaTrader"):
        read_mt5_export(source, Timeframe.H1, "Europe/Athens")
