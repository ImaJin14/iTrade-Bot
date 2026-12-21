# Roadmap

A phase is done only when its acceptance test passes. "Partial" means tested code
exists, but the phase does not meet its test yet.

| # | Phase | Status | Done when |
|---|---|---|---|
| 1 | Strategy documentation | **Drafted, waiting for owner approval** | `ats strategy` prints "complete" and the owner approves |
| 2 | Multi-asset architecture | Partial | All four asset classes load real contract terms |
| 3 | Market data | Partial: public crypto only | Forex, index and gold history loads and passes gap checks |
| 4 | Original strategy | Partial: upload, versions and rule blocks | Every owner example gives the expected answer in a test |
| 5 | Backtesting and validation | Partial: engine and command; needs longer history | Walk-forward report on real data, with realistic costs |
| 6 | Risk and portfolio | Partial: engine done | Limits hold across several venues at once |
| 7 | Adaptive intelligence | Not started | Beats the plain strategy out of sample, or is left out |
| 8 | Broker and exchange orders | Not started | Fault tests pass on demo accounts |
| 9 | Dashboard and API | Partial: strategy page only | Shows live paper state; all emergency controls work |
| 10 | Paper trading | Not started | Agreed number of trades matches the backtest within tolerance |
| 11 | Supervised live | Locked | Every gate has evidence and the owner activates it |
| 12 | Autonomous live | Locked | Supervised results reviewed; the owner activates it |

Not started either: economic calendar, machine learning, PostgreSQL and Redis, Docker
deployment, alerts, user accounts and two-factor login, encrypted credential storage.
