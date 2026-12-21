from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
import yaml
from conftest import T0, H, instrument
from fake_mt5 import FakeMt5
from fastapi.testclient import TestClient
from test_blocks_library import BARS, OB, bars, filled

from ats import bot as bot_module
from ats.bot import Bot, BotSettings, load_settings
from ats.calendar import load_calendar
from ats.cli import main
from ats.control import Mode
from ats.lock import single_process
from ats.runtime import Runtime
from ats.venues import PaperAccount
from ats.web import create_app

ROOT = Path(__file__).parents[1]
RISK, STRATEGY = ROOT / "config/risk.yaml", ROOT / "config/strategy.yaml"
ROWS = [*BARS, (109, 110, 103.5, 105), (105, 120, 104.5, 119), (119, 120, 118, 119)]


class Prices:
    """A price source whose clock the test controls."""

    def __init__(self, rows=ROWS):
        self.rows, self.broken = rows, False

    def candles(self, symbol, timeframe, since, until=None):
        if self.broken:
            raise ConnectionError("no network")
        return [c for c in bars(self.rows) if c.close_time <= until and c.open_time >= since]


def settings(**kw):
    base = dict(
        account="paper", prices="ccxt", exchange="test", equity="10000",
        markets=[dict(symbol="X", costs=dict(spread="0", slippage="0"), margin_rate="0.01")],
        skip_unknown_checks=["regime_suitable", "instrument_liquid", "no_major_event",
                             "volatility_within_limits"],
    )  # fmt: skip
    return BotSettings.model_validate(base | kw)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    prices = Prices()

    def connect(config, state, api):
        from ats.market import Market

        inst = instrument("X", contract_size=D(1), size_step=D(1), min_size=D(1))
        m = config.markets[0]
        market = Market(instrument=inst, costs=m.costs, margin_rate=m.margin_rate,
                        quote_to_account=D(1))  # fmt: skip
        return PaperAccount(state / "paper.db", config.equity, {inst.key: market}), prices

    monkeypatch.setattr(bot_module, "_connect", connect)

    def make(**kw):
        return Bot(settings(**kw), tmp_path, RISK)

    return tmp_path, prices, make


def activate(make_dir, text):
    from ats.audit import AuditLog
    from ats.library import StrategyLibrary

    library = StrategyLibrary(make_dir / "strategies.db", AuditLog(make_dir / "audit.db"))
    library.activate(library.upload(text, "me").hash, "me")


def play(bot, first, last):
    for hour in range(first, last + 1):
        bot.step(T0 + hour * H)


def state(path):
    return Runtime(path / "runtime.db").state()


def test_full_trade_with_a_restart_at_every_step(rig):
    path, _, make = rig
    with pytest.raises(ValueError, match="no strategy"):
        make()
    activate(path, filled())
    make().control.set_mode(Mode.PAPER, "me")
    for hour in range(10, len(ROWS) + 1):
        bot = make()
        assert bot.control.mode is Mode.PAPER
        bot.step(T0 + hour * H)
        bot.step(T0 + hour * H + timedelta(seconds=30))
        if hour == 15:
            (waiting,) = state(path)["orders"]
            assert (waiting["entry"], waiting["size"]) == ("104", "20")
        if hour == 16:
            assert len(state(path)["positions"]) == 1
    final = state(path)
    (trade,) = final["trades"]
    assert (float(trade["profit"]), trade["reason"]) == (300, "take_profit")
    assert float(final["money"]["equity"]) == 10300 and final["problems"] == {}
    assert len(bot.audit.events("order.intent")) == 1 and bot.audit.verify()


def test_no_trading_when_off_paused_or_late(rig):
    path, _, make = rig
    activate(path, filled())
    bot = make()
    play(bot, 10, 14)  # mode is research
    bot.control.set_mode(Mode.PAPER, "me")
    bot.control.pause("me")
    bot.step(T0 + 15 * H)
    assert state(path)["orders"] == []
    assert bot.book.reserved("paper") == []  # a refused order must not hold risk
    bot.control.resume("me")
    bot.step(T0 + 18 * H + timedelta(hours=5))  # signals from hours ago are not taken
    assert state(path)["orders"] == [] and state(path)["trades"] == []


def test_price_failure_stops_entries_and_is_shown(rig):
    path, prices, make = rig
    activate(path, filled())
    bot = make()
    bot.control.set_mode(Mode.PAPER, "me")
    play(bot, 10, 14)
    bot.control.pause("me")
    prices.broken = True
    bot.step(T0 + 15 * H)
    assert "no network" in state(path)["problems"]["t:X"]
    prices.broken = False
    bot.control.resume("me")
    bot.step(T0 + 15 * H + timedelta(minutes=1))
    assert state(path)["problems"] == {} and len(state(path)["orders"]) == 1


def test_emergency_stop_cancels_orders_but_keeps_positions(rig):
    path, _, make = rig
    activate(path, filled())
    bot = make()
    bot.control.set_mode(Mode.PAPER, "me")
    play(bot, 10, 15)
    assert len(state(path)["orders"]) == 1
    bot.control.halt("drill")
    bot.step(T0 + 15 * H + timedelta(minutes=1))
    assert state(path)["orders"] == []


def test_emergency_stop_does_not_close_positions(rig):
    path, _, make = rig
    activate(path, filled())
    bot = make()
    bot.control.set_mode(Mode.PAPER, "me")
    play(bot, 10, 16)
    bot.control.halt("drill")
    bot.step(T0 + 16 * H + timedelta(minutes=1))
    assert len(state(path)["positions"]) == 1
    bot.step(T0 + 17 * H)  # its own take-profit still works
    assert state(path)["trades"][0]["reason"] == "take_profit"


def test_dashboard_controls_reach_the_bot(rig):
    path, _, make = rig
    activate(path, filled())
    web = TestClient(create_app(path, RISK, STRATEGY, "a-long-test-password"))
    assert web.get("/api/state").status_code == 401
    assert web.post("/api/control/halt").status_code == 401
    assert web.post("/api/commands/close_all").status_code == 401
    web.headers["Authorization"] = "Bearer a-long-test-password"
    assert web.get("/api/state").json()["bot"] is None
    bot = make()
    assert web.post("/api/control/paper").json()["mode"] == "paper"
    play(bot, 10, 16)
    seen = web.get("/api/state").json()
    (position,) = seen["bot"]["positions"]
    assert seen["bot"]["limits"][4]["used"] > 0

    # Pausing leaves the position alone; closing is its own command.
    web.post("/api/control/pause")
    later = T0 + 16 * H + timedelta(minutes=1)
    bot.step(later)
    assert len(state(path)["positions"]) == 1
    web.post("/api/commands/close?argument=wrong")
    web.post("/api/commands/cancel_pending")
    web.post(f"/api/commands/close?argument={position['id']}")
    web.post("/api/commands/close_all")
    bot.step(later)
    results = [c["result"] for c in web.get("/api/state").json()["commands"]]
    expected = ["0 closed", "1 closed", "0 cancelled", "failed: no such open position"]
    assert results == expected
    assert state(path)["positions"] == [] and state(path)["trades"][0]["reason"] == "manual"

    halted = web.post("/api/control/halt").json()
    assert halted["entries_allowed"] is False
    assert web.post("/api/control/resume").status_code == 409
    web.post("/api/control/clear-halt")
    assert web.get("/api/state").json()["paused"] is True
    assert web.post("/api/control/research").json()["mode"] == "research"
    assert web.post("/api/control/autonomous_live").status_code == 404
    assert web.post("/api/commands/buy_everything").status_code == 404


def test_new_strategy_stops_trading_and_cancels_old_orders(rig):
    path, _, make = rig
    activate(path, filled())
    bot = make()
    bot.control.set_mode(Mode.PAPER, "me")
    play(bot, 10, 15)
    assert len(state(path)["orders"]) == 1
    activate(path, filled(version="2"))
    bot.step(T0 + 15 * H + timedelta(minutes=1))
    assert state(path)["orders"] == [] and bot.control.mode is Mode.RESEARCH
    assert state(path)["strategy"]["version"] == "2"


def test_paper_account_refuses_changed_terms(rig):
    path, _, make = rig
    activate(path, filled())
    make()
    with pytest.raises(ValueError, match="new --state"):
        make(equity="999")


def test_market_must_be_in_the_strategy(rig):
    path, _, make = rig
    activate(path, filled(instruments=["EURUSD"]))
    with pytest.raises(ValueError, match="does not list X"):
        make()


def test_demo_account_places_a_real_terminal_order(tmp_path):
    api = FakeMt5()
    offset = timedelta(hours=2)  # the broker's winter clock
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    # The same chart at EURUSD prices, ending now.
    for i, (o, h, low, c) in enumerate(BARS):
        stamp = (now - (len(BARS) - i) * H + offset).timestamp()
        o, h, low, c = (float(round(D(str(v)) / 100, 5)) for v in (o, h, low, c))
        api.rates.append(dict(time=stamp, open=o, high=h, low=low, close=c, tick_volume=1))
    activate(tmp_path, filled(instruments=["EURUSD"], proposer_params=OB))
    config = settings(
        account="mt5_demo", prices="mt5", server_timezone="Etc/GMT-2", equity=None,
        markets=[dict(symbol="EURUSD", asset_class="forex", kind="cfd",
                      costs=dict(spread="0.0001", slippage="0"))],
    )  # fmt: skip
    bot = Bot(config, tmp_path, RISK, api)
    bot.control.set_mode(Mode.PAPER, "me")
    bot.step(now + timedelta(seconds=5))
    assert state(tmp_path)["problems"] == {}
    # 1% of 10,000 over a 520 pip stop, spread included, is 0.019 lots.
    (sent,) = api.requests
    assert (sent["volume"], sent["price"], sent["sl"], sent["tp"]) == (0.01, 1.04, 0.99, 1.19)
    bot.step(now + timedelta(seconds=35))
    assert len(api.requests) == 1


def test_one_process_per_state_folder(tmp_path):
    with single_process(tmp_path / "l"), pytest.raises(RuntimeError, match="already running"):
        with single_process(tmp_path / "l"):
            pass
    with single_process(tmp_path / "l"):
        pass


def test_example_settings_are_valid_and_mistakes_are_caught(tmp_path, capsys):
    assert load_settings(ROOT / "config/bot.example.yaml").account == "paper"
    with pytest.raises(ValueError, match="needs MetaTrader"):
        settings(account="mt5_demo")
    bad = tmp_path / "bot.yaml"
    bad.write_text(yaml.safe_dump(dict(account="real")))
    assert main(["--state", str(tmp_path), "run", "--once", "--settings", str(bad)]) == 1


def test_calendar_knows_what_it_does_not_cover(tmp_path):
    file = tmp_path / "news.csv"
    file.write_text(
        "# covers 2026-01-05T00:00:00+00:00 2026-01-10T00:00:00+00:00\n"
        "time,currency,impact,title\n"
        "2026-01-06T13:30:00+00:00,usd,High,CPI\n"
        "2026-01-07T13:30:00+00:00,EUR,low,Survey\n"
    )
    news, half = load_calendar(file), timedelta(minutes=30)
    cpi = datetime(2026, 1, 6, 13, 30, tzinfo=UTC)

    def blocked(currencies, at):
        return news.blocked(currencies, at, half, half)

    assert blocked({"EUR", "USD"}, cpi - half) is True
    assert blocked({"EUR", "USD"}, cpi + timedelta(minutes=31)) is False
    assert blocked({"GBP", "JPY"}, cpi) is False
    assert blocked({"EUR"}, cpi + timedelta(days=1)) is False  # low impact
    assert blocked({"USD"}, cpi + timedelta(days=30)) is None


@pytest.mark.network
def test_paper_trading_on_real_prices(tmp_path):
    """The shipped example settings against the real exchange, restarted once."""
    frames = dict(trend_timeframes=["4h"], instruments=["BTC/USD"])
    trend = dict(id="t", description="", evaluator="trend_direction",
                 params=dict(timeframe="4h", swing_strength=2, break_by="close"))  # fmt: skip
    activate(tmp_path, filled(**frames, mandatory=[trend]))
    config = load_settings(ROOT / "config/bot.example.yaml")
    for _ in range(2):
        bot = Bot(config, tmp_path, RISK)
        if bot.control.mode is Mode.RESEARCH:
            bot.control.set_mode(Mode.PAPER, "ci")
        now = datetime.now(UTC)
        bot.step(now)
        seen = state(tmp_path)
        assert seen["problems"] == {}
        (market,) = seen["markets"]
        assert float(market["price"]) > 0 and market["regime"]
        assert now - datetime.fromisoformat(market["at"]) < timedelta(hours=1, minutes=5)
        assert float(seen["money"]["equity"]) == 500
    assert bot.audit.verify()
