"""Read-only public market data from crypto exchanges through CCXT. No keys, no orders."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from ats.marketdata import check_series
from ats.models import FIXED_DURATIONS, AssetClass, Candle, ContractKind, Instrument, Timeframe


class CcxtData:
    def __init__(self, exchange: str, client: Any = None) -> None:
        if client is None:
            import ccxt

            client = getattr(ccxt, exchange)({"enableRateLimit": True})
        self.name = exchange
        self._client = client
        self._client.load_markets()

    def instrument(self, symbol: str) -> Instrument:
        """Contract terms from the exchange. Raises if it does not publish one we need."""
        import ccxt

        market = self._client.market(symbol)
        if self._client.precisionMode != ccxt.TICK_SIZE:
            raise ValueError(f"{self.name} does not publish tick sizes in a supported form")
        if market.get("inverse"):
            raise ValueError("inverse contracts need different profit maths and are unsupported")
        kinds = {"spot": ContractKind.SPOT, "swap": ContractKind.PERPETUAL}
        kind = kinds.get(market["type"], ContractKind.FUTURE)
        contract = market.get("contractSize") if market.get("contract") else 1
        minimum = market["limits"]["amount"]["min"]
        step, tick = market["precision"]["amount"], market["precision"]["price"]
        missing = [
            name
            for name, value in (
                ("contract", contract),
                ("min", minimum),
                ("step", step),
                ("tick", tick),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"{self.name} {symbol} does not publish: {', '.join(missing)}")
        maximum = market["limits"]["amount"].get("max")
        return Instrument(
            venue=self.name,
            symbol=symbol,
            asset_class=AssetClass.CRYPTO,
            kind=kind,
            quote_currency=market["quote"],
            contract_size=Decimal(str(contract)),
            tick_size=Decimal(str(tick)),
            size_step=Decimal(str(step)),
            min_size=Decimal(str(minimum)),
            max_size=Decimal(str(maximum)) if maximum else None,
            correlation_group="crypto",
        )

    def candles(
        self, symbol: str, timeframe: Timeframe, since: datetime, until: datetime | None = None
    ) -> list[Candle]:
        """Closed candles only, oldest first."""
        size = FIXED_DURATIONS[timeframe]
        end = min(until or datetime.now(UTC), datetime.now(UTC))
        cursor = int(since.timestamp() * 1000)
        found: dict[datetime, Candle] = {}
        while cursor < int(end.timestamp() * 1000):
            rows = self._client.fetch_ohlcv(symbol, timeframe.value, cursor, 500)
            if not rows:
                break
            for ts, o, h, low, c, volume in rows:
                opened = datetime.fromtimestamp(ts / 1000, UTC)
                if opened < since or opened + size > end:
                    continue
                found[opened] = Candle(
                    open_time=opened,
                    close_time=opened + size,
                    open=Decimal(str(o)),
                    high=Decimal(str(h)),
                    low=Decimal(str(low)),
                    close=Decimal(str(c)),
                    volume=Decimal(str(volume or 0)),
                )
            following = int(rows[-1][0]) + int(size.total_seconds() * 1000)
            if following <= cursor:
                break
            cursor = following
        result = [found[k] for k in sorted(found)]
        check_series(result)
        return result
