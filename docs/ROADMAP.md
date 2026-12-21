# Roadmap

A phase is done only when its acceptance test passes. "Partial" means tested code
exists, but the phase does not meet its test yet.

| # | Phase | Status | Done when |
|---|---|---|---|
| 1 | Strategy documentation | **Drafted, waiting for owner approval** | `ats strategy` prints "complete" and the owner approves |
| 2 | Multi-asset architecture | Partial: crypto verified; the rest needs a broker | All four asset classes load real contract terms |
| 3 | Market data | Partial: crypto live, MetaTrader 5 import built | Forex, index and gold history loads and passes gap checks |
| 4 | Original strategy | Partial: upload, versions and rule blocks | Every owner example gives the expected answer in a test |
| 5 | Backtesting and validation | Partial: walk-forward built; needs longer history | Walk-forward report on real data, with realistic costs |
| 6 | Risk and portfolio | **Done** | Limits hold across several venues at once |
| 7 | Adaptive intelligence | Partial: conditions and comparison built; no evidence yet | Beats the plain strategy out of sample, or is left out |
| 8 | Broker and exchange orders | Partial: MetaTrader 5 demo connection built, never used on a real terminal | Fault tests pass on demo accounts |
| 9 | Dashboard and API | **Done** | Shows live paper state; all emergency controls work |
| 10 | Paper trading | Partial: runs on live prices; no results yet | Agreed number of trades matches the backtest within tolerance |
| 11 | Supervised live | Locked | Every gate has evidence and the owner activates it |
| 12 | Autonomous live | Locked | Supervised results reviewed; the owner activates it |

Not started: machine-learning models, PostgreSQL and Redis, phone alerts, separate user
accounts and two-factor login, orders on crypto exchanges, partial exits and trailing stops,
an automatic news feed (the calendar is a file you update). Live trading has no code path:
`LIVE_ADAPTERS` is empty.
