from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
import yaml
from conftest import FREE, T0, H, candle, instrument, limits, setup
from fastapi.testclient import TestClient

from ats.backtest import run_backtest
from ats.blocks import (
    WINDOW,
    average_true_range,
    builtin_registry,
    find_breaks,
    find_sweeps,
    find_swings,
    problems,
)
from ats.cli import main
from ats.control import Mode, SystemControl
from ats.library import LibraryError, StrategyLibrary, parse
from ats.marketdata import MarketView
from ats.models import Side, Timeframe
from ats.paper import PaperBroker
from ats.qualification import WAIVABLE
from ats.strategy import StrategyEngine
from ats.web import create_app

ROOT = Path(__file__).parents[1]
TEMPLATE = (ROOT / "config/templates/smc.yaml").read_text()

# Falls to a low, bounces, sweeps that low, then breaks the bounce high: a bullish CHOCH.
BARS = [
    (110, 111, 108, 109), (109, 112, 107, 108), (108, 109, 103, 104), (104, 106, 102, 105),
    (105, 108, 104, 107), (107, 109, 105, 106), (106, 107, 101, 101.5), (101.5, 103, 100, 102),
    (102, 106, 101.5, 105), (105, 107, 104, 106), (106, 106.5, 102, 103), (103, 104, 99, 101),
    (101, 105, 100.5, 104.5), (104.5, 109, 104, 108.5), (108.5, 110, 107, 109),
]  # fmt: skip


def bars(rows=BARS):
    return [candle(i, *row) for i, row in enumerate(rows)]


def mirror(rows=BARS):
    return [(200 - o, 200 - low, 200 - h, 200 - c) for o, h, low, c in rows]


def test_swings_and_breaks_by_hand():
    lows = [(s.index, s.price) for s in find_swings(bars(), 1) if not s.is_high]
    assert lows == [(3, 102), (7, 100), (11, 99)]
    assert [(b.index, b.side.value, b.kind) for b in find_breaks(bars(), 1, "close")] == [
        (6, "sell", "initial"),
        (13, "buy", "choch"),
    ]


def test_mirrored_chart_gives_mirrored_result():
    real, flipped = find_breaks(bars(), 1, "close"), find_breaks(bars(mirror()), 1, "close")
    assert [(b.index, b.kind) for b in real] == [(b.index, b.kind) for b in flipped]
    assert all(a.side is not b.side for a, b in zip(real, flipped, strict=True))


def test_wick_and_close_differ():
    rows = [*BARS[:12], (101, 108, 100.5, 104)]
    assert find_breaks(bars(rows), 1, "wick")[-1].index == 12
    assert find_breaks(bars(rows), 1, "close")[-1].index == 6


def test_sweep_needs_the_close_back_inside():
    assert (11, Side.BUY) in find_sweeps(bars(), 1, 1)
    rows = [*BARS[:11], (103, 104, 99, 99.5), (99.5, 105, 99.2, 104.5)]
    assert not [s for s in find_sweeps(bars(rows), 1, 1) if s[1] is Side.BUY]
    assert (12, Side.BUY) in find_sweeps(bars(rows), 1, 2)


def test_nothing_already_seen_changes_when_candles_are_added():
    full = find_breaks(bars(), 1, "close")
    for end in range(1, len(BARS) + 1):
        assert find_breaks(bars(BARS[:end]), 1, "close") == [b for b in full if b.index < end]


def test_atr():
    assert average_true_range(bars(), 2) == D(4)  # ranges 5 and 3
    assert average_true_range(bars()[:2], 2) is None


OB = dict(
    timeframe="1h", swing_strength=1, break_by="close", kind="choch", zone="range",
    entry_at="near_edge", require_untouched=True, max_age_candles=20, atr_period=2,
    stop_buffer_atr="0", target_r="3",
)  # fmt: skip
CHOCH = dict(
    timeframe="1h", swing_strength=1, break_by="close", reclaim_within=1, max_gap=5,
    within_candles=5,
)  # fmt: skip


def filled(**kw) -> str:
    """The shipped template with test values in it."""
    data = yaml.safe_load(TEMPLATE)
    for name in ("trend_definition", "market_structure_definition", "entry_rules", "exit_rules",
                 "stop_loss_rule", "take_profit_rule", "invalidation_rule",
                 "setup_cancellation_rule", "reentry_rule", "max_trades"):  # fmt: skip
        data[name] = "test"
    data |= dict(
        trend_timeframes=["1h"],
        order_lifetime_minutes=600,
        sessions=["any"],
        instruments=["X"],
        proposer_params=OB,
    )
    data["mandatory"] = [
        dict(id="c", description="", evaluator="sweep_then_choch", params=CHOCH),
    ]
    return yaml.safe_dump(data | kw)


def view(rows=BARS):
    return MarketView({Timeframe.H1: bars(rows)}, T0 + len(rows) * H)


def test_order_block_levels_by_hand():
    engine = StrategyEngine(parse(filled()), builtin_registry())
    got = engine.propose(view(), "t:X")
    # The leg starts at the low of candle 11, a down candle from 104 to 99.
    assert (got.side, got.entry, got.stop_loss, got.take_profit) == (Side.BUY, 104, 99, 119)
    assert engine.evaluate(view(), got).authorised
    short = engine.propose(view(mirror()), "t:X")
    assert (short.side, short.entry, short.stop_loss, short.take_profit) == (Side.SELL, 96, 101, 81)
    # Price comes back to the zone, so an untouched block is no longer offered.
    assert engine.propose(view([*BARS, (109, 110, 103.5, 105)]), "t:X") is None


@pytest.mark.parametrize("hour,ok", [(6, True), (8, False), (23, False)])
def test_session_uses_the_named_time_zone(hour, ok):
    params = dict(timezone="Africa/Douala", windows=[["07:00", "09:00"]], weekdays=["mon"])
    check = builtin_registry().evaluators["session"]
    assert check(MarketView({}, T0 + hour * H), setup(), params).passed is ok
    assert not check(MarketView({}, T0 + timedelta(days=1, hours=6)), setup(), params).passed


def test_other_rules():
    rules, s = builtin_registry().evaluators, setup("104", "99", "119")
    base = dict(timeframe="1h", swing_strength=1, break_by="close")
    assert rules["trend_direction"](view(), s, base).passed
    assert rules["structure_break"](view(), s, base | dict(kind="any", within_candles=2)).passed
    late = base | dict(kind="any", within_candles=1)
    assert not rules["structure_break"](view(), s, late).passed
    sweep = dict(timeframe="1h", swing_strength=1, reclaim_within=1, within_candles=4)
    assert rules["liquidity_sweep"](view(), s, sweep).passed
    assert rules["moving_average_side"](view(), s, dict(timeframe="1h", period=5)).passed
    size = dict(timeframe="1h", atr_period=2, min_atr="1", max_atr="1.3")
    assert rules["stop_size"](view(), s, size).passed  # 5 / 4 = 1.25
    assert not rules["stop_size"](view(), s, size | dict(max_atr="1.2")).passed


def test_uploaded_strategy_runs_in_the_backtester(audit):
    strategy = parse(filled())
    control = SystemControl(":memory:", audit, strategy, limits(), code="v1")
    control.set_mode(Mode.PAPER, "test")
    inst = instrument("X", contract_size=D(1), size_step=D(1), min_size=D(1))
    broker = PaperBroker(
        cash=D(10000), instruments={"t:X": inst}, costs={"t:X": FREE}, fx=lambda c, t: D(1),
        margin_rate={"t:X": D("0.01")},
    )  # fmt: skip
    rows = [*BARS, (109, 110, 103.5, 105), (105, 120, 104.5, 119), (119, 120, 118, 119)]
    report = run_backtest(
        engine=StrategyEngine(strategy, builtin_registry()), limits=limits(), broker=broker,
        control=control, audit=audit, instrument_key="t:X", candles=bars(rows),
        timeframes=[], base=Timeframe.H1, waived=WAIVABLE,
    )  # fmt: skip
    # One block, one order, 1% risked at 5 per unit, closed at three times the risk.
    assert (report.trades, report.net_profit, report.expectancy_r) == (1, 300, 3)


def test_template_is_a_draft_that_says_what_is_missing():
    found = problems(parse(TEMPLATE))
    assert "proposer: zone: not answered" in found
    assert "rule trading-hours: windows: not answered" in found
    assert problems(parse(filled())) == []


@pytest.mark.parametrize(
    "text,why",
    [
        ("- a", "not a strategy file"),
        ("a: [", "not a readable"),
        ("a: &x [1]\nb: *x", "aliases"),
        ("id: a\nversion: '1'\nrisk_per_trade: 1", "risk_per_trade"),
        ("!!python/object/apply:os.system ['true']", "not a readable"),
        ("x" * 300_000, "too large"),
    ],
)
def test_bad_files_are_refused(text, why):
    with pytest.raises(LibraryError, match=why):
        parse(text)


def test_bad_blocks_are_explained():
    bad = dict(id="z", description="", evaluator="magic", params={})
    zone = OB | dict(zone="shadow", swing_strength=0, extra=1)
    found = "\n".join(
        problems(parse(filled(mandatory=[bad, dict(bad, params={})], proposer_params=zone)))
    )
    for part in ("used twice", "unknown block 'magic'", "zone", "swing_strength", "extra"):
        assert part in found


def test_versions_switching_and_going_back(audit):
    library = StrategyLibrary(":memory:", audit)
    assert library.active() is None
    library.upload(filled(), "me")
    library.upload(filled(), "me")  # the same file again is harmless
    assert len(library.entries()) == 1 and library.active() is None
    with pytest.raises(LibraryError, match="change the version"):
        library.upload(filled(minimum_reward_to_risk="4"), "me")
    library.upload(filled(version="2", minimum_reward_to_risk="4"), "me")
    library.upload(TEMPLATE.replace('version: "1"', 'version: "3"'), "me")
    with pytest.raises(LibraryError, match="cannot activate"):
        library.activate("3", "me")
    for version in ("1", "2", "1"):
        library.activate(version, "me")
        assert library.active().version == version
    assert "+minimum_reward_to_risk: '4'" in library.diff("1", "2")
    assert len(audit.events("strategy.activated")) == 3


def test_switching_stops_a_process_that_still_has_the_old_rules(tmp_path, audit):
    old = SystemControl(tmp_path / "c.db", audit, parse(filled()), limits(), code="v1")
    old.set_mode(Mode.PAPER, "me")
    assert old.entries_allowed
    new = SystemControl(tmp_path / "c.db", audit, parse(filled(version="2")), limits(), code="v1")
    assert not old.entries_allowed
    assert new.entries_allowed and new.mode is Mode.RESEARCH


def test_cli_round_trip(tmp_path, capsys):
    run = ["--state", str(tmp_path), "strategy"]
    good = tmp_path / "s.yaml"
    good.write_text(filled())
    assert main([*run, "check", str(good)]) == 0
    assert main([*run, "upload", str(good)]) == 0
    assert main([*run, "activate", "1"]) == 0
    assert "version 1 is in use" in capsys.readouterr().out
    assert main([*run, "list"]) == 0
    assert "in use" in capsys.readouterr().out
    assert main([*run, "activate", "9"]) == 1
    assert main([*run, "upload", str(tmp_path / "absent.yaml")]) == 1


def test_web_page(tmp_path):
    files = (ROOT / "config/risk.yaml", ROOT / "config/strategy.yaml")
    with pytest.raises(RuntimeError, match="ATS_TOKEN"):
        create_app(tmp_path, *files, "short")
    web = TestClient(
        create_app(
            tmp_path,
            ROOT / "config/risk.yaml",
            ROOT / "config/strategy.yaml",
            "a-long-test-password",
        )
    )
    assert "Upload a strategy" in web.get("/").text
    assert web.get("/api/strategies").status_code == 401
    assert web.post("/api/strategies", content=filled()).status_code == 401
    web.headers["Authorization"] = "Bearer a-long-test-password"
    first = web.post("/api/strategies", content=filled()).json()
    assert first["problems"] == [] and first["active"] is False
    switched = web.post(f"/api/strategies/{first['hash']}/activate").json()
    assert switched == {"version": "1", "mode": "research"}
    second = web.post("/api/strategies", content=filled(version="2")).json()
    assert "+version: '2'" in web.get(f"/api/diff/{first['hash']}/{second['hash']}").text
    assert web.get("/api/strategies/1").text == filled()
    pdf = web.post("/api/strategies", content=b"%PDF-1.7\xff\xfe")
    assert pdf.status_code == 422 and "PDF" in pdf.json()["detail"]
    assert web.post("/api/strategies", content=b"a" * 300_000).status_code == 413


def test_window_is_large_enough_for_every_setting():
    assert WINDOW >= 2 * 50 + 1


def test_returned_to_order_block_and_when_it_breaks():
    rule = builtin_registry().evaluators["returned_to_order_block"]
    base = dict(timeframe="1h", swing_strength=1, break_by="close", kind="any", zone="range",
                max_age_candles=20, entry_timeframe="1h", within_candles=1)  # fmt: skip
    buy = setup("104", "99", "119")
    assert not rule(view(), buy, base).passed  # price is still above the block
    back = [*BARS, (109, 110, 103.5, 105)]
    assert rule(view(back), buy, base).passed
    assert not rule(view(back), setup("104", "109", "89", Side.SELL), base).passed
    # The body is 101 to 103: a close at 100 ends it without breaking the swing low at 99.
    broken = [*BARS, (109, 110, 99.5, 100), (100, 104, 99.5, 103)]
    assert "closed through" in rule(view(broken), buy, base | dict(zone="body")).evidence


def test_liquidity_ahead_must_be_untaken():
    rule = builtin_registry().evaluators["liquidity_ahead"]
    params = dict(timeframe="1h", swing_strength=1)
    assert "112" in rule(view(), setup("104", "99", "119"), params).evidence
    taken = [*BARS, (109, 113, 108, 112)]
    assert not rule(view(taken), setup("104", "99", "119"), params).passed


def test_backtest_command(tmp_path, capsys):
    data = tmp_path / "d.csv"
    rows = [*BARS, (109, 110, 103.5, 105), (105, 120, 104.5, 119), (119, 120, 118, 119)]
    lines = ["open_time,close_time,open,high,low,close,volume"]
    for c in bars(rows):
        lines.append(f"{c.open_time},{c.close_time},{c.open},{c.high},{c.low},{c.close},0")
    data.write_text("\n".join(lines))
    (tmp_path / "s.yaml").write_text(filled())
    market = yaml.safe_load((ROOT / "config/markets/eurusd-example.yaml").read_text())
    market["instrument"] |= dict(contract_size="1", size_step="1", min_size="1")
    market["costs"] = dict(spread="0", slippage="0")
    market["overnight"] = {}
    (tmp_path / "m.yaml").write_text(yaml.safe_dump(market))
    run = [
        "backtest",
        "--file",
        str(tmp_path / "s.yaml"),
        "--market",
        str(tmp_path / "m.yaml"),
        "--data",
        str(data),
        "--equity",
        "10000",
        "--trades",
        str(tmp_path / "t.csv"),
    ]
    assert main(run) == 0
    out = capsys.readouterr().out
    assert "trades: 1" in out and "average result: 3.00 R" in out and "not checked" in out
    assert len((tmp_path / "t.csv").read_text().splitlines()) == 2
