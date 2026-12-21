"""Command line: inspect the strategy, size a trade, fetch data, use the safety controls."""

from __future__ import annotations

import argparse
import csv
import getpass
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ats.audit import AuditLog
from ats.blocks import problems
from ats.control import ControlError, Gate, Mode, SystemControl
from ats.library import LibraryError, StrategyLibrary, parse
from ats.models import FIXED_DURATIONS, AssetClass, ContractKind, Instrument, Timeframe
from ats.risk import Costs, RiskLimits, load_limits, loss_per_unit
from ats.strategy import StrategySpec, load_strategy


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="ats", description=__doc__)
    root.add_argument("--strategy", type=Path, default=Path("config/strategy.yaml"))
    root.add_argument("--risk", type=Path, default=Path("config/risk.yaml"))
    root.add_argument("--state", type=Path, default=Path("var"))
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="mode, halts and what blocks each mode")
    strategy = sub.add_parser("strategy", help="check, upload and switch strategies")
    actions = strategy.add_subparsers(dest="action")
    actions.add_parser("list", help="every uploaded version")
    for name, text in (("check", "check a file without saving"), ("upload", "save a version")):
        actions.add_parser(name, help=text).add_argument("file", type=Path)
    for name, text in (("show", "print a version"), ("activate", "use a version")):
        actions.add_parser(name, help=text).add_argument("version")
    diff = actions.add_parser("diff", help="compare two versions")
    diff.add_argument("old")
    diff.add_argument("new")
    web = sub.add_parser("web", help="strategy upload page on this machine")
    web.add_argument("--port", type=int, default=8000)
    sub.add_parser("pause", help="stop new entries; positions are not touched")
    sub.add_parser("resume", help="allow new entries again")
    halt = sub.add_parser("halt", help="emergency stop for new entries; leaves live mode")
    halt.add_argument("reason")
    sub.add_parser("clear-halt", help="clear a halt; entries stay paused")
    mode = sub.add_parser("mode", help="change operating mode")
    mode.add_argument("target", type=Mode, choices=list(Mode))
    evidence = sub.add_parser("evidence", help="record proof for an activation gate")
    evidence.add_argument("gate", type=Gate, choices=list(Gate))
    evidence.add_argument("reference")
    sub.add_parser("audit-verify", help="check the audit log has not been altered")

    size = sub.add_parser("size", help="what the smallest trade risks on a small account")
    for name in ("equity", "stop-distance", "contract-size", "min-size"):
        size.add_argument(f"--{name}", type=Decimal, required=True)
    size.add_argument("--step", type=Decimal, help="size step; defaults to the minimum size")
    size.add_argument("--spread", type=Decimal, default=Decimal(0))
    size.add_argument("--quote-to-account", type=Decimal, default=Decimal(1))

    test = sub.add_parser("backtest", help="replay a strategy file on saved candles")
    test.add_argument("--file", type=Path, required=True)
    test.add_argument("--market", type=Path, required=True)
    test.add_argument("--data", type=Path, required=True)
    test.add_argument("--equity", type=Decimal, required=True)
    test.add_argument("--trades", type=Path, help="also save every trade to this CSV")

    fetch = sub.add_parser("fetch", help="download public crypto candles to CSV")
    fetch.add_argument("exchange")
    fetch.add_argument("symbol")
    fetch.add_argument("timeframe", type=Timeframe, choices=list(FIXED_DURATIONS))
    fetch.add_argument("--days", type=int, default=30)
    fetch.add_argument("--out", type=Path, required=True)
    return root


def _size(args: argparse.Namespace, limits: RiskLimits) -> int:
    step = args.step or args.min_size
    instrument = Instrument(
        venue="calc",
        symbol="X",
        asset_class=AssetClass.FOREX,
        kind=ContractKind.CFD,
        quote_currency="X",
        contract_size=args.contract_size,
        tick_size=Decimal("0.00001"),
        size_step=step,
        min_size=args.min_size,
    )
    # Only the stop distance matters here, so the price level is arbitrary.
    entry = args.stop_distance * 10
    costs = Costs(spread=args.spread, slippage=Decimal(0))
    per_unit = loss_per_unit(
        entry, args.stop_distance * 9, instrument, costs, args.quote_to_account
    )
    budget = args.equity * limits.risk_per_trade
    size = budget / per_unit // step * step
    smallest = args.min_size * per_unit
    print(f"risk budget: {budget:.2f} ({limits.risk_per_trade:.2%} of {args.equity})")
    print(f"smallest trade risks: {smallest:.2f} ({smallest / args.equity:.2%})")
    if size < args.min_size:
        print("result: REFUSED, the smallest size is over budget")
        return 1
    print(f"result: size {size}, risking {size * per_unit:.2f}")
    return 0


def _fetch(args: argparse.Namespace) -> int:
    from ats.ccxt_data import CcxtData

    since = datetime.now(UTC) - timedelta(days=args.days)
    candles = CcxtData(args.exchange).candles(args.symbol, args.timeframe, since)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["open_time", "close_time", "open", "high", "low", "close", "volume"])
        for c in candles:
            writer.writerow(
                [
                    c.open_time.isoformat(),
                    c.close_time.isoformat(),
                    c.open,
                    c.high,
                    c.low,
                    c.close,
                    c.volume,
                ]
            )
    print(f"{len(candles)} closed candles written to {args.out}")
    return 0 if candles else 1


def _backtest(args: argparse.Namespace, limits: RiskLimits) -> int:
    from ats.backtest import run_backtest, strategy_timeframes
    from ats.blocks import builtin_registry
    from ats.market import load_candles, load_market
    from ats.paper import PaperBroker
    from ats.qualification import WAIVABLE
    from ats.strategy import StrategyEngine

    spec = parse(args.file.read_text(encoding="utf-8"))
    if problems(spec):
        return _report(spec)
    market = load_market(args.market)
    candles = load_candles(args.data)
    base = candles[0].timeframe
    key = market.instrument.key
    broker = PaperBroker(
        cash=args.equity,
        instruments={key: market.instrument},
        costs={key: market.costs},
        fx=lambda currency, at: market.quote_to_account,
        margin_rate={key: market.margin_rate},
        overnight={key: market.overnight.terms()},
    )
    audit = AuditLog(":memory:")
    control = SystemControl(":memory:", audit, spec, limits)
    control.set_mode(Mode.PAPER, "backtest")
    report = run_backtest(
        engine=StrategyEngine(spec, builtin_registry()),
        limits=limits,
        broker=broker,
        control=control,
        audit=audit,
        instrument_key=key,
        candles=candles,
        timeframes=strategy_timeframes(spec),
        base=base,
        waived=WAIVABLE,
    )

    def show(value: Decimal | None, style: str) -> str:
        return "n/a" if value is None else format(value, style)

    print(f"{candles[0].open_time:%Y-%m-%d} to {candles[-1].close_time:%Y-%m-%d}, {base} candles")
    print(f"trades: {report.trades}")
    print(f"win rate: {show(report.win_rate, '.1%')}")
    print(f"average result: {show(report.expectancy_r, '.2f')} R")
    print(f"profit factor: {show(report.profit_factor, '.2f')}")
    print(f"net result: {report.net_profit:.2f} on {args.equity}")
    print(f"largest drawdown: {report.max_drawdown:.1%}")
    print(f"longest losing streak: {report.longest_losing_streak}")
    print(f"fees and overnight charges: {report.total_costs:.2f} (spread is in the prices)")
    if report.halted:
        print(f"STOPPED EARLY by a safety limit: {report.halted}")
    print("not checked: " + ", ".join(report.waived_checks))
    for reason, count in sorted(report.rejections.items(), key=lambda r: -r[1]):
        print(f"  {count} setups refused: {reason}")
    if args.trades:
        with args.trades.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["opened", "closed", "side", "size", "entry", "exit", "R", "reason"])
            for t in broker.closed:
                writer.writerow(
                    [
                        t.opened_at,
                        t.closed_at,
                        t.side,
                        t.size,
                        t.entry,
                        t.exit,
                        f"{t.r_multiple:.2f}",
                        t.exit_reason,
                    ]
                )
    return 0


def _report(spec: StrategySpec) -> int:
    print(f"{spec.id} {spec.version} ({spec.content_hash[:12]})")
    found = problems(spec)
    for problem in found:
        print(f"  {problem}")
    print(f"{len(found)} to fix before it can run" if found else "ready to activate")
    return 1 if found else 0


def _strategy(args: argparse.Namespace, library: StrategyLibrary, active: StrategySpec) -> int:
    actor = getpass.getuser()
    match args.action:
        case None:
            return _report(active)
        case "check":
            return _report(parse(args.file.read_text(encoding="utf-8")))
        case "upload":
            entry = library.upload(args.file.read_text(encoding="utf-8"), actor)
            _report(parse(library.source(entry.hash)))
            print("saved; it is not in use until you activate it")
        case "list":
            for e in library.entries():
                state = "in use" if e.active else f"{len(e.problems)} to fix" if e.problems else ""
                print(f"{e.version:<10} {e.hash[:12]} {e.uploaded_at[:16]} {e.id} {state}".rstrip())
        case "show":
            print(library.source(args.version))
        case "diff":
            print(library.diff(args.old, args.new) or "no differences")
        case "activate":
            spec = library.activate(args.version, actor)
            print(f"version {spec.version} is in use")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    limits = load_limits(args.risk)
    if args.command == "size":
        return _size(args, limits)
    if args.command == "fetch":
        return _fetch(args)

    if args.command == "backtest":
        try:
            return _backtest(args, limits)
        except (LibraryError, OSError, ValueError) as error:
            print(f"refused: {error}", file=sys.stderr)
            return 1
    if args.command == "web":
        import uvicorn

        from ats.web import create_app

        uvicorn.run(create_app(args.state, args.risk), host="127.0.0.1", port=args.port)
        return 0

    args.state.mkdir(parents=True, exist_ok=True)
    audit = AuditLog(args.state / "audit.db")
    if args.command == "audit-verify":
        intact = audit.verify()
        print("audit log intact" if intact else "AUDIT LOG HAS BEEN ALTERED")
        return 0 if intact else 1
    library = StrategyLibrary(args.state / "strategies.db", audit)
    spec = library.active() or load_strategy(args.strategy)
    if args.command == "strategy":
        try:
            code = _strategy(args, library, spec)
        except (LibraryError, OSError, UnicodeDecodeError) as error:
            print(f"refused: {error}", file=sys.stderr)
            return 1
        if args.action != "activate":
            return code
        spec = library.active() or spec
    control = SystemControl(args.state / "control.db", audit, spec, limits)
    actor = getpass.getuser()
    try:
        match args.command:
            case "pause":
                control.pause(actor)
            case "resume":
                control.resume(actor)
            case "halt":
                control.halt(args.reason)
            case "clear-halt":
                control.clear_halt(actor)
            case "evidence":
                control.record_evidence(args.gate, args.reference, actor)
            case "mode":
                phrase = input("Confirmation phrase: ") if args.target.is_live else ""
                control.set_mode(args.target, actor, phrase)
    except ControlError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    print(f"mode: {control.mode}")
    print(f"new entries: {'allowed' if control.entries_allowed else 'STOPPED'}")
    if control.halt_reason:
        print(f"halted: {control.halt_reason}")
    for mode in list(Mode)[1:]:
        for blocker in control.blockers(mode):
            print(f"  {mode} blocked: {blocker}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
