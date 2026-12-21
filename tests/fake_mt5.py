"""A small stand-in for the MetaTrader 5 package, with its real names and quirks."""

from types import SimpleNamespace as NS


class FakeMt5:
    ACCOUNT_TRADE_MODE_DEMO, ACCOUNT_TRADE_MODE_REAL = 0, 2
    ORDER_TYPE_BUY, ORDER_TYPE_SELL, ORDER_TYPE_BUY_LIMIT, ORDER_TYPE_SELL_LIMIT = 0, 1, 2, 3
    POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1
    TRADE_ACTION_DEAL, TRADE_ACTION_PENDING, TRADE_ACTION_REMOVE = 1, 5, 8
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    ORDER_TIME_GTC, ORDER_TIME_SPECIFIED = 0, 2
    ORDER_STATE_CANCELED, ORDER_STATE_FILLED, ORDER_STATE_REJECTED = 2, 4, 5
    TRADE_RETCODE_PLACED, TRADE_RETCODE_DONE, TRADE_RETCODE_DONE_PARTIAL = 10008, 10009, 10010
    DEAL_ENTRY_IN, DEAL_ENTRY_OUT = 0, 1
    TIMEFRAME_H1, TIMEFRAME_H4 = 16385, 16388

    def __init__(self):
        self.mode, self.connected, self.retcode, self.silent = 0, True, None, False
        self.orders, self.positions, self.history, self.deals = [], [], [], []
        self.requests, self.rates, self.down = [], [], False
        self.ticket = 100

    def initialize(self):
        return True

    def last_error(self):
        return (-1, "fake")

    def account_info(self):
        return NS(trade_mode=self.mode, equity=10000.0)

    def terminal_info(self):
        return NS(connected=self.connected)

    def symbol_select(self, symbol, on):
        return symbol in ("EURUSD", "XAUUSD", "US500")

    def symbol_info(self, symbol):
        gold = symbol == "XAUUSD"
        return NS(
            currency_profit="USD", trade_contract_size=100.0 if gold else 100000.0,
            trade_tick_size=0.01 if gold else 0.00001, trade_tick_value=1.0, volume_step=0.01,
            volume_min=0.01, volume_max=50.0, bid=1.1, ask=1.1002, filling_mode=2,
        )  # fmt: skip

    def order_calc_margin(self, kind, symbol, volume, price):
        return volume * 100000 * price / 30

    def copy_rates_range(self, symbol, frame, start, end):
        return [r for r in self.rates if start.timestamp() <= r["time"] <= end.timestamp()]

    def order_send(self, request):
        self.requests.append(request)
        if self.silent:
            return None
        if self.retcode:
            return NS(retcode=self.retcode, comment="refused")
        self.ticket += 1
        if request["action"] == self.TRADE_ACTION_REMOVE:
            gone = next(o for o in self.orders if o.ticket == request["order"])
            self.orders.remove(gone)
            gone.state = self.ORDER_STATE_CANCELED
            self.history.append(gone)
        elif request["action"] == self.TRADE_ACTION_PENDING:
            self.orders.append(NS(
                ticket=self.ticket, magic=request["magic"], symbol=request["symbol"],
                volume_initial=request["volume"], volume_current=request["volume"],
                price_open=request["price"], sl=request["sl"], tp=request["tp"],
                type=request["type"], state=1,
            ))  # fmt: skip
        elif "position" in request:
            gone = next(p for p in self.positions if p.ticket == request["position"])
            self.positions.remove(gone)
            self.deals.append(self.deal(gone, 1, gone.time + 3600, 30.0))
        return NS(retcode=self.TRADE_RETCODE_DONE, comment="done")

    def deal(self, p, entry, at, profit):
        return NS(position_id=p.ticket, magic=p.magic if entry == 0 else 0, entry=entry, time=at,
                  profit=profit, swap=-1.0, commission=-2.0, fee=0.0)  # fmt: skip

    def fill(self, at):
        o = self.orders.pop()
        p = NS(ticket=o.ticket, magic=o.magic, symbol=o.symbol, volume=o.volume_initial,
               price_open=o.price_open, sl=o.sl, tp=o.tp, type=o.type - 2, time=at, profit=5.0,
               swap=0.0)  # fmt: skip
        self.positions.append(p)
        self.deals.append(self.deal(p, 0, at, 0.0))

    def positions_get(self):
        return None if self.down else tuple(self.positions)

    def orders_get(self):
        return None if self.down else tuple(self.orders)

    def history_orders_get(self, start, end):
        return tuple(self.history)

    def history_deals_get(self, start, end):
        return tuple(d for d in self.deals if start.timestamp() <= d.time <= end.timestamp())
