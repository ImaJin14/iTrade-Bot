# Architecture

```
candles -> MarketView -> StrategyEngine -> RiskEngine -> qualify() -> OrderManager -> venue
          (closed only)  (your rules)      (sets size)   (12 checks)  (sends once)
                               every decision -> AuditLog
                  SystemControl: mode, pause, halt, gates
```

| Module | Job |
|---|---|
| `marketdata` | Views that cannot show an unclosed candle; resampling; gap detection |
| `strategy` | Versioned, hashed specification; mandatory, confirmation and optional rules |
| `blocks` | Ready-made rules a strategy file can combine |
| `library` | Upload, version, compare and switch strategies |
| `risk` | Portfolio-wide limits and position size |
| `qualification` | The twelve pre-trade checks, with a reason for every rejection |
| `execution` | Order storage, duplicate prevention, reconciliation |
| `control` | Modes, activation gates, pause and halt |
| `audit` | Append-only log in a hash chain |
| `pipeline` | One decision path for backtests and trading |
| `book` | One risk book for all accounts, with risk reserved before each order |
| `loop`, `bot` | The trading process: prices, account, safety, decisions |
| `venues`, `mt5` | The paper account (rebuilt from its journal) and MetaTrader 5 demo |
| `runtime`, `web` | State and commands between the bot and the dashboard |
| `regime`, `research`, `calendar` | Market conditions, walk-forward tests, news times |
| `paper`, `backtest` | Simulated venue, shared by backtests and paper trading |
| `ccxt_data` | Read-only public crypto candles and contract terms |

## Decisions

**A modular monolith first.** The brief asks for independent services. The modules
have separate responsibilities and typed boundaries, so they can be split later. One
process with one risk engine makes it much easier to guarantee that two engines never
exceed the portfolio limits together.

**SQLite for now.** Orders, control state and audit use it with full synchronous
writes. PostgreSQL and Redis arrive with the server deployment.

**MetaTrader 5 runs on Windows.** Its official Python package needs the terminal beside it,
so for forex, gold and indices the whole bot runs on one Windows machine. Crypto paper
trading runs on Linux with Docker. The adapter accepts demo accounts only.

**A silent account blocks all accounts.** If one broker stops reporting, total risk is
unknown, so no engine may open a trade until it reports again.

**Unknown means no.** A missing answer, a crashed rule, a missing data source or an
order timeout always blocks the trade.

**Changes disarm the system.** Mode and evidence are tied to a fingerprint of the
strategy, the risk limits and the code. If any of them changes, the system returns to
research mode and the evidence is void.

## Known limits

- The simulator fills whole orders. It has no partial fills, order book or liquidation.
- Spread and slippage are constant per instrument, so news spikes are understated.
- Daily limits use the UTC day. Your broker's day may differ.
- All accounts in one risk book must report in one currency. Paper accounts use a fixed rate.
- A deposit or withdrawal looks like a profit or loss until the next day, week or month starts.
- The correlation check uses groups or a matrix you supply. It does not compute one yet.
- A deleted tail of the audit log can only be spotted by comparing with a backup.
- `audit.db` and `control.db` are plain files: anyone with access to the machine can
  replace them. Server hardening belongs to the deployment phase.
