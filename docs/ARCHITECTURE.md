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
| `library`, `web` | Upload, version, compare and switch strategies |
| `risk` | Portfolio-wide limits and position size |
| `qualification` | The twelve pre-trade checks, with a reason for every rejection |
| `execution` | Order storage, duplicate prevention, reconciliation |
| `control` | Modes, activation gates, pause and halt |
| `audit` | Append-only log in a hash chain |
| `paper`, `backtest` | Simulated venue, shared by backtests and paper trading |
| `ccxt_data` | Read-only public crypto candles and contract terms |

## Decisions

**A modular monolith first.** The brief asks for independent services. The modules
have separate responsibilities and typed boundaries, so they can be split later. One
process with one risk engine makes it much easier to guarantee that two engines never
exceed the portfolio limits together.

**SQLite for now.** Orders, control state and audit use it with full synchronous
writes. PostgreSQL and Redis arrive with the server deployment.

**MetaTrader 5 needs a bridge.** The official Python package is Windows-only, while the
brief asks for a Linux server. The plan is a small Windows machine running the terminal
and a bridge, with the platform on Linux. Third-party packages can run the terminal under
Wine on Linux instead; that is cheaper, but adds unofficial code to the order path.

**Unknown means no.** A missing answer, a crashed rule, a missing data source or an
order timeout always blocks the trade.

**Changes disarm the system.** Mode and evidence are tied to a fingerprint of the
strategy, the risk limits and the code. If any of them changes, the system returns to
research mode and the evidence is void.

## Known limits

- The simulator fills whole orders. It has no partial fills, order book or liquidation.
- Spread and slippage are constant per instrument, so news spikes are understated.
- Daily limits use the UTC day. Your broker's day may differ.
- The correlation check uses groups or a matrix you supply. It does not compute one yet.
- A deleted tail of the audit log can only be spotted by comparing with a backup.
- `audit.db` and `control.db` are plain files: anyone with access to the machine can
  replace them. Server hardening belongs to the deployment phase.
