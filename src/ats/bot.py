"""Read the bot settings file, put the parts together and keep the loop running."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, model_validator

from ats.audit import AuditLog
from ats.blocks import builtin_registry
from ats.book import RiskBook
from ats.calendar import load_calendar
from ats.control import SystemControl
from ats.execution import OrderManager
from ats.library import StrategyLibrary
from ats.loop import LoopSettings, TradingLoop
from ats.market import Market, OvernightTerms
from ats.models import AssetClass, ContractKind, Frozen, Positive
from ats.qualification import Check
from ats.risk import Costs, load_limits
from ats.runtime import Runtime
from ats.strategy import StrategyEngine
from ats.venues import Account, PaperAccount, PriceSource


class MarketSettings(Frozen):
    symbol: str
    costs: Costs
    margin_rate: Positive = Decimal(1)
    quote_to_account: Positive = Decimal(1)
    overnight: OvernightTerms = Field(default_factory=OvernightTerms)
    # MetaTrader does not say what kind of market a symbol is, so the owner must.
    asset_class: AssetClass | None = None
    kind: ContractKind | None = None
    correlation_group: str | None = None


class BotSettings(Frozen):
    account: Literal["paper", "mt5_demo"]
    prices: Literal["ccxt", "mt5"]
    exchange: str | None = None
    server_timezone: str | None = None
    equity: Positive | None = None
    poll_seconds: int = Field(default=30, ge=5, le=600)
    markets: list[MarketSettings] = Field(min_length=1)
    calendar: Path | None = None
    news_minutes_before: int = Field(default=30, ge=0)
    news_minutes_after: int = Field(default=30, ge=0)
    blocked_regimes: list[str] = Field(default_factory=list)
    skip_unknown_checks: list[Check] = Field(default_factory=list)

    @model_validator(mode="after")
    def _complete(self) -> BotSettings:
        if self.prices == "ccxt" and not self.exchange:
            raise ValueError("exchange is needed for crypto prices")
        if self.prices == "mt5" and not self.server_timezone:
            raise ValueError("server_timezone is needed for MetaTrader 5")
        if self.account == "paper" and self.equity is None:
            raise ValueError("equity is needed for a paper account")
        if self.account == "mt5_demo" and self.prices != "mt5":
            raise ValueError("a MetaTrader 5 account needs MetaTrader 5 prices")
        return self


def load_settings(path: Path) -> BotSettings:
    return BotSettings.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _connect(settings: BotSettings, state: Path, api: Any) -> tuple[Account, PriceSource]:
    if settings.prices == "ccxt":
        from ats.ccxt_data import CcxtData

        assert settings.exchange is not None and settings.equity is not None
        data = CcxtData(settings.exchange, api)
        markets = {}
        for m in settings.markets:
            instrument = data.instrument(m.symbol)
            markets[instrument.key] = Market(
                instrument=instrument,
                costs=m.costs,
                margin_rate=m.margin_rate,
                quote_to_account=m.quote_to_account,
                overnight=m.overnight,
            )
        return PaperAccount(state / "paper.db", settings.equity, markets), data

    from ats.mt5 import Mt5Demo

    if api is None:
        import importlib

        api = importlib.import_module("MetaTrader5")
    assert settings.server_timezone is not None
    terminal = Mt5Demo(api, state / "mt5.db", server_timezone=settings.server_timezone)
    for m in settings.markets:
        if m.asset_class is None or m.kind is None:
            raise ValueError(f"{m.symbol} needs asset_class and kind")
        terminal.add_market(m.symbol, m.asset_class, m.kind, m.costs, m.correlation_group)
    if settings.account == "mt5_demo":
        return terminal, terminal
    assert settings.equity is not None
    fixed = {
        key: market.model_copy(update={"overnight": m.overnight, "costs": m.costs})
        for (key, market), m in zip(terminal.markets.items(), settings.markets, strict=True)
    }
    return PaperAccount(state / "paper.db", settings.equity, fixed), terminal


class Bot:
    """Everything one trading process holds. Rebuilt when the active strategy changes."""

    def __init__(self, settings: BotSettings, state: Path, risk: Path, api: Any = None) -> None:
        state.mkdir(parents=True, exist_ok=True)
        self._risk_file, self._settings = risk, settings
        self._state = state
        self.audit = AuditLog(state / "audit.db")
        self.library = StrategyLibrary(state / "strategies.db", self.audit)
        self.runtime = Runtime(state / "runtime.db")
        self.account, self._source = _connect(settings, state, api)
        age = timedelta(seconds=max(120, settings.poll_seconds * 4))
        self.book = RiskBook(state / "risk.db", max_age=age)
        self._calendar = load_calendar(settings.calendar) if settings.calendar else None
        self._hash = ""
        self._build()

    def _build(self) -> None:
        spec = self.library.active()
        if spec is None:
            raise ValueError("no strategy is active; upload one and activate it first")
        limits = load_limits(self._risk_file)
        self.control = SystemControl(self._state / "control.db", self.audit, spec, limits)
        orders = OrderManager(self._state / "orders.db", self.account, self.control, self.audit)
        if self._hash:
            orders.cancel_all_pending()  # they were placed under the old rules
        settings = self._settings
        self.loop = TradingLoop(
            engine=StrategyEngine(spec, builtin_registry()),
            limits=limits,
            account=self.account,
            source=self._source,
            orders=orders,
            control=self.control,
            audit=self.audit,
            book=self.book,
            runtime=self.runtime,
            settings=LoopSettings(
                waived=frozenset(settings.skip_unknown_checks),
                blocked_regimes=frozenset(settings.blocked_regimes),
                news_before=timedelta(minutes=settings.news_minutes_before),
                news_after=timedelta(minutes=settings.news_minutes_after),
            ),
            calendar=self._calendar,
            last_candle=getattr(self.account, "last_candle", None),
        )
        self._hash = spec.content_hash

    def step(self, now: datetime) -> None:
        active = self.library.active()
        if active is not None and active.content_hash != self._hash:
            self._build()
        self.loop.step(now)

    def run(self, wait: Callable[[float], None] = time.sleep) -> None:
        while True:
            self.step(datetime.now(UTC))
            wait(self._settings.poll_seconds)
