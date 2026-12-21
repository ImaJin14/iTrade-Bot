# iTrade-Bot

A rules-first trading platform for forex, crypto, indices and gold. It trades one
person's written strategy, limits risk across the whole portfolio, and records why
every setup was taken or refused.

> **Status: foundation. It cannot place real orders.** There is no live venue adapter
> in this build, and the strategy has not been written down yet. No result here says
> anything about profitability.

## Next step

Fill in [`config/templates/smc.yaml`](config/templates/smc.yaml) and upload it. You can
change it whenever you like: see [changing your strategy](docs/BLOCKS.md). The questions in
[`docs/STRATEGY_SPEC.md`](docs/STRATEGY_SPEC.md) help you settle each rule.

## Set up

Needs Python 3.11 or later.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[crypto,web,dev]"
pytest
```

## Use

```bash
ats strategy upload my.yaml   # save a new version
ats strategy activate 1       # use it, or go back to an old one
ats strategy list             # every version; also: check, show, diff
ATS_TOKEN=... ats web         # the same on a web page, on this machine only
ats status        # current mode, and what blocks each mode
ats pause         # stop new entries; open positions are not touched
ats halt "why"    # emergency stop for new entries
ats audit-verify  # check that the audit log was not altered

# Can a $500 account take this gold trade? (100 oz lot, 0.01 minimum, $10 stop)
ats size --equity 500 --contract-size 100 --min-size 0.01 --stop-distance 10

# Real public candles, no account needed
ats fetch kraken BTC/USD 1h --days 30 --out data/btc.csv
```

With the placeholder 1% risk, that gold trade is **refused**: the smallest size risks
$10, which is 2% of the account. Check contract sizes with your own broker.

## Safety rules in the code

- A failed or crashing mandatory rule blocks the trade. No score can override it.
- Only the risk engine sets size. It rounds down and never up to a broker's minimum.
- An order is stored before it is sent. After a timeout, nothing new is sent on that
  instrument until the venue has confirmed what happened.
- Live modes need recorded evidence, confirmed limits and a typed phrase.
- Any change to the strategy, limits or code switches live modes off.

See [architecture](docs/ARCHITECTURE.md) and the [roadmap](docs/ROADMAP.md).

Trading can lose all the money you put in. This is software, not financial advice.
