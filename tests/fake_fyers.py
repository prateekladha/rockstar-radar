"""A scriptable stand-in for the FYERS v3 SDK client, for testing the real-money order path without a
broker. It keeps an order book and derives net positions from fills, and it can be told to misbehave the
way a real broker does: lose a reply after accepting an order, drop a request before it arrives, reject,
fill partially, or reject an order after first accepting it.

Usage: patch `server.broker_orders._model` to return one FakeFyers instance.
"""
from __future__ import annotations

WORKING, FILLED, CANCELLED, REJECTED = 6, 2, 1, 5


def _ist_now() -> str:
    """FYERS's orderDateTime: 'DD-MMM-YYYY hh:mm:ss' in IST (api-docs/v3 order book: "02-Aug-2023 13:01:42")."""
    from radar.utils import now_ist
    return now_ist().strftime('%d-%b-%Y %H:%M:%S')


class FakeFyers:
    def __init__(self, ltp: float = 100.0):
        self.orders: dict[str, dict] = {}
        self.seq = 0
        self.default_ltp = ltp
        self.ltp: dict[str, float] = {}
        self.auto_fill_market = True      # market orders fill immediately at LTP
        # Real FYERS (owner's account, 2026-12-16): an SL-M stop (type 3) is turned into an SL-Limit (type 4) with a
        # protection limit ~1.5% beyond the trigger, and a modify must carry the order's actual type.
        self.stop_limit_conversion = False
        self.strict_modify_type = False
        self.fail_next: list[str] = []    # queue of failure modes applied to successive place_order calls
        self.place_calls = 0
        self.fail_cancels = 0             # next N cancel_order calls fail transiently (order stays working)
        self.hide_new_for_reads = 0       # an order accepted now is missing from the next N order-book reads
        self._hidden: dict[str, int] = {}
        self.cancel_lag_reads = 0         # an accepted cancel only shows in the book after this many reads
        self._cancelling: dict[str, int] = {}
        self.order_time = None            # fixed orderDateTime for new orders (see _order_time); None = the clock
        self.empty_positions = False      # positions() answers ok with an empty list
        self.report_pnl = False           # positions() reports unrealised P&L (see _unreal)
        self.available = 174000.0         # funds(): Available Balance
        self.funds_calls = 0
        # Real FYERS (owner's account, 2026-12-16): an order's tradedPrice is the fills' average TRUNCATED to 2 decimals
        # (GLENMARK 1@3124.90 + 2@3125.00 -> 3124.96, true average 3124.9667); the trade book has each fill.
        self.truncate_traded_price = False
        self.trades: list[dict] = []
        self.tradebook_calls = 0

    # ---- test controls -------------------------------------------------------------------------------
    def fill(self, oid: str, price: float | None = None, qty: int | None = None) -> None:
        o = self.orders[oid]
        want = o['qty'] - o['filledQty'] if qty is None else qty
        px = price if price is not None else (o['limitPrice'] or o['stopPrice']
                                              or self.ltp.get(o['symbol'], self.default_ltp))
        # (as FYERS's trade book: each fill carries its order's product and tag - verified 2026-12-17)
        self.trades.append({'orderNumber': o['id'], 'symbol': o['symbol'], 'tradedQty': want, 'tradePrice': px,
                            'side': o['side'], 'productType': o.get('productType', 'INTRADAY'),
                            'orderTag': o.get('orderTag', '')})
        o['filledQty'] += want
        if self.truncate_traded_price:
            fills = [t for t in self.trades if t['orderNumber'] == o['id']]
            avg = sum(t['tradedQty'] * t['tradePrice'] for t in fills) / sum(t['tradedQty'] for t in fills)
            o['tradedPrice'] = int(avg * 100) / 100.0
        else:
            o['tradedPrice'] = px
        o['status'] = FILLED if o['filledQty'] >= o['qty'] else WORKING

    def trigger_stop(self, oid: str) -> None:
        """A stop-limit's trigger is hit: FYERS shows it as a plain LIMIT order at its protection price."""
        o = self.orders[oid]
        o['type'], o['stopPrice'] = 1, 0

    def user_modify(self, oid: str, **prices) -> None:
        """The user moves a price in the FYERS app (no API call of ours)."""
        self.orders[oid].update(prices)

    def reject_later(self, oid: str) -> None:
        """The broker accepted the order (returned an id) and then RMS/exchange rejected it."""
        self.orders[oid]['status'] = REJECTED

    def _order_time(self) -> str:
        """The orderDateTime a new order is stamped with: `order_time` when the test set one ('DD-Mon-YYYY hh:mm:ss'
        IST - a test about a time of day must say when its orders were placed, never depend on the wall clock),
        else now."""
        return self.order_time or _ist_now()

    def by_tag(self, tag: str) -> list[dict]:
        return [o for o in self.orders.values() if o['orderTag'] == f'1:{tag}']

    def manual(self, symbol: str, side: int, qty: int, price: float | None = None, product: str = 'INTRADAY') -> str:
        """A trade the user placed BY HAND in the FYERS app: no app tag, source 'M' (mobile), filled at once."""
        self.seq += 1
        oid = str(1000 + self.seq)
        self.orders[oid] = {
            'id': oid, 'symbol': symbol, 'qty': int(qty), 'type': 2, 'side': side, 'limitPrice': 0,
            'stopPrice': 0, 'productType': product, 'status': WORKING, 'filledQty': 0, 'tradedPrice': 0,
            'orderTag': '2:Untagged', 'source': 'M', 'orderDateTime': self._order_time()}
        self.fill(oid, price)
        return oid

    def manual_order(self, symbol: str, side: int, qty: int, *, type: int = 1, limit: float = 0, stop: float = 0,
                     product: str = 'INTRADAY') -> str:
        """A WORKING order the user placed by hand in the FYERS app (limit 1 / SL-M 3 / SL-L 4): untagged, not filled."""
        self.seq += 1
        oid = str(1000 + self.seq)
        self.orders[oid] = {
            'id': oid, 'symbol': symbol, 'qty': int(qty), 'type': type, 'side': side, 'limitPrice': limit,
            'stopPrice': stop, 'productType': product, 'status': WORKING, 'filledQty': 0, 'tradedPrice': 0,
            'orderTag': '2:Untagged', 'source': 'M', 'orderDateTime': self._order_time()}
        return oid

    def working(self) -> list[dict]:
        return [o for o in self.orders.values() if o['status'] == WORKING]

    def net(self, symbol: str) -> int:
        return sum(o['filledQty'] * o['side'] for o in self.orders.values() if o['symbol'] == symbol)

    # ---- SDK surface used by server/broker_orders.py ---------------------------------------------------
    def place_order(self, data: dict) -> dict:
        self.place_calls += 1
        mode = self.fail_next.pop(0) if self.fail_next else None
        if mode == 'never_arrives':                 # dropped before the broker saw it
            raise ConnectionError('connection reset before send')
        if mode == 'reject':
            return {'s': 'error', 'code': -99, 'message': 'RMS: order rejected'}
        self.seq += 1
        oid = str(1000 + self.seq)
        tag = data.get('orderTag')
        self.orders[oid] = {
            'id': oid, 'symbol': data['symbol'], 'qty': int(data['qty']), 'type': data['type'],
            'side': data['side'], 'limitPrice': data.get('limitPrice') or 0,
            'stopPrice': data.get('stopPrice') or 0, 'productType': data.get('productType'),
            'status': WORKING, 'filledQty': 0, 'tradedPrice': 0,
            'orderTag': f'1:{tag}' if tag else '2:Untagged', 'orderDateTime': self._order_time()}
        if self.hide_new_for_reads:
            self._hidden[oid] = self.hide_new_for_reads
        if data['type'] == 3 and self.stop_limit_conversion:
            o = self.orders[oid]; sp = float(data.get('stopPrice') or 0)
            o['type'] = 4
            raw = sp * (1 - 0.015) if data['side'] == -1 else sp * (1 + 0.015)
            o['limitPrice'] = round(round(raw / 0.05) * 0.05, 2)        # tick-aligned, as the broker's are
        if data['type'] == 2 and self.auto_fill_market:
            self.fill(oid, self.ltp.get(data['symbol'], self.default_ltp))
        if mode == 'reply_lost':                    # accepted by the broker, but we never hear back
            raise TimeoutError('read timed out')
        return {'s': 'ok', 'code': 1101, 'message': 'Order submitted', 'id': oid}

    def modify_order(self, data: dict) -> dict:
        o = self.orders.get(str(data.get('id')))
        if o is None or o['status'] != WORKING:
            return {'s': 'error', 'code': -51, 'message': 'order not modifiable'}
        self.modify_calls = getattr(self, 'modify_calls', []) + [dict(data)]
        if self.strict_modify_type and int(data.get('type') or 0) != int(o['type']):
            return {'s': 'error', 'code': -50, 'message': 'order type mismatch'}
        if int(o['type']) == 4 and ('limitPrice' not in data or 'stopPrice' not in data):
            return {'s': 'error', 'code': -50, 'message': 'limitPrice and stopPrice required for a stop-limit'}
        for k in ('limitPrice', 'stopPrice', 'qty'):
            if k in data:
                o[k] = data[k]
        return {'s': 'ok', 'code': 1101, 'id': o['id']}

    def cancel_order(self, data: dict) -> dict:
        if self.fail_cancels:
            self.fail_cancels -= 1
            raise ConnectionError('cancel failed: connection reset')
        o = self.orders.get(str(data.get('id')))
        if o is None or o['status'] != WORKING:
            return {'s': 'error', 'code': -51, 'message': 'order not cancellable'}
        if self.cancel_lag_reads:
            self._cancelling.setdefault(o['id'], self.cancel_lag_reads)   # accepted; takes effect a little later
        else:
            o['status'] = CANCELLED
        return {'s': 'ok', 'code': 1103, 'id': o['id']}

    def orderbook(self) -> dict:
        visible = []
        for oid in list(self._cancelling):
            self._cancelling[oid] -= 1
            if self._cancelling[oid] < 0:
                if self.orders[oid]['status'] == WORKING:
                    self.orders[oid]['status'] = CANCELLED
                del self._cancelling[oid]
        for oid, o in self.orders.items():
            if self._hidden.get(oid):
                self._hidden[oid] -= 1          # the broker's book lags: not listed yet
                continue
            visible.append(dict(o))
        return {'s': 'ok', 'orderBook': visible}

    def tradebook(self) -> dict:
        self.tradebook_calls += 1
        return {'s': 'ok', 'tradeBook': [dict(t) for t in self.trades]}

    def positions(self) -> dict:
        if self.empty_positions:
            return {'s': 'ok', 'netPositions': []}
        # One row per (symbol, productType), in the order each first traded - as FYERS returns them.
        keys = list(dict.fromkeys((o['symbol'], o.get('productType') or 'INTRADAY')
                                  for o in self.orders.values() if o['filledQty']))
        def mine(sym, prod):
            return [o for o in self.orders.values()
                    if o['symbol'] == sym and (o.get('productType') or 'INTRADAY') == prod and o['filledQty']]
        def avg(sym, prod, side):
            f = [(o['filledQty'], o['tradedPrice']) for o in mine(sym, prod) if o['side'] == side]
            q = sum(x for x, _ in f)
            return round(sum(x * p for x, p in f) / q, 2) if q else 0
        return {'s': 'ok', 'netPositions': [
            {'symbol': s, 'productType': prod, 'netQty': sum(o['filledQty'] * o['side'] for o in mine(s, prod)),
             'ltp': self.ltp.get(s, self.default_ltp), 'buyAvg': avg(s, prod, 1), 'sellAvg': avg(s, prod, -1),
             # FYERS's realised P&L = matched quantity x (sell average - buy average) - matches the owner's CIPLA
             # stop-out on 2026-12-16 (14 x (1519.00 - 1530.90) = -166.60). Reported with report_pnl.
             'realized_profit': self._realized(s, prod, mine, avg) if self.report_pnl else 0.0,
             # unrealized_profit is not on FYERS's documented position page: by default the fake leaves it out of
             # the P&L (0.0, as before); with report_pnl it reports (ltp - buy average) x net for longs and
             # (sell average - ltp) x |net| for shorts.
             'unrealized_profit': self._unreal(s, prod, mine, avg) if self.report_pnl else 0.0}
            for s, prod in keys]}

    def _realized(self, s, prod, mine, avg) -> float:
        bq = sum(o['filledQty'] for o in mine(s, prod) if o['side'] == 1)
        sq = sum(o['filledQty'] for o in mine(s, prod) if o['side'] == -1)
        return round(min(bq, sq) * (avg(s, prod, -1) - avg(s, prod, 1)), 2) if (bq and sq) else 0.0

    def _unreal(self, s, prod, mine, avg) -> float:
        net = sum(o['filledQty'] * o['side'] for o in mine(s, prod))
        ltp = self.ltp.get(s, self.default_ltp)
        if net > 0:
            return round((ltp - avg(s, prod, 1)) * net, 2)
        if net < 0:
            return round((avg(s, prod, -1) - ltp) * -net, 2)
        return 0.0

    def funds(self) -> dict:
        self.funds_calls += 1
        return {'s': 'ok', 'fund_limit': [{'id': 10, 'title': 'Available Balance', 'equityAmount': self.available}]}
