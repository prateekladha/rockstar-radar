"""A fake FYERS account at the SDK level (the object `broker_orders._model` returns), for the swing end-to-end harness.

It answers in the response shapes of the FYERS API v3 docs, so the app's REAL parsers in server/broker_orders.py run:
  holdings()      fyers.in/api-docs/v3/api/account/holdings   rows {symbol, quantity (start of day), remainingQuantity,
                                                               qty_t1, holdingType HLD|T1}
  positions()     api-docs/v3/api/trading/positions            netPositions[] one row per (symbol, productType)
  funds()         api-docs/v3/api/account/funds                fund_limit[] {title, equityAmount}
  place_order()   api-docs/v3/api/trading/order-placement      {s: ok, id} - an RMS rejection shows in the order book
  orderbook()     api-docs/v3/api/trading/order-book           orderBook[] status 2 filled / 5 rejected / 6 pending /
                                                               1 cancelled; orderTag comes back prefixed '1:'
  orderhistory()  api-docs/v3/api/reports/order-history        data[] {id_fyers, status text, tradedQty, traded_price}

What it models (one demat + trading account):
  * CNC (delivery) and INTRADAY are separate positions; INTRADAY rows are injected by the test;
  * T+1: a CNC buy is a CNC position on its day, a T1 holding the next session, settled (HLD) the session after.
    `t1_style` = 'qty_t1' reports a T1 row's shares only in qty_t1 (quantity 0); 'quantity' reports them in quantity;
  * a CNC SELL needs DDPI, or an eDIS authorisation for that stock today (else rejected, as FYERS does); it can sell
    settled + T1 shares (BTST) but never more than is held (CNC cannot go short);
  * market orders fill at the session's open price (from `prices`), unless the symbol is `stuck` (circuit: no
    counter-party), when the order stays pending until the session ends; DAY orders still pending at the end of
    the session are cancelled by the exchange - either only when the next session starts (still Pending when the app
    reads the book at 15:33) or at once at 15:30 (`close_book`, Canceled or Expired when the app reads it);
  * cash: a buy debits it at once; a sale's proceeds are usable the same day (FYERS credits them; the app counts only
    80 %). "Limit at start of the day" is the cash at the session's start.
  * the owner can trade by hand (`manual_order`, no app tag) - the app must never cancel those.
Nothing here talks to a network.
"""
from __future__ import annotations

import itertools


class FakeCncFyers:
    def __init__(self, prices: dict, cash: float, *, ddpi: bool = True, t1_style: str = 'qty_t1'):
        self.prices = prices                  # {symbol: {day: (open, close)}}
        self.cash = float(cash)
        self.sod_cash = float(cash)
        self.ddpi = ddpi
        self.edis: set = set()
        self.t1_style = t1_style
        self.day = None
        self.demat: dict = {}                 # settled (HLD) shares
        self.t1: dict = {}                    # bought last session, settles next session
        self.today: dict = {}                 # symbol -> {'buy': n, 'sell': n, 'bv': value, 'sv': value} (CNC)
        self.sold_from_holdings: dict = {}    # today's sales out of start-of-day holdings
        self.intraday_rows: list = []         # INTRADAY netPositions rows the test adds
        self.book: dict = {}                  # today's orders by id
        self.history: list = []               # every order of earlier sessions (order-history rows)
        self.stuck: set = set()
        self.lose_reply: set = set()          # symbols whose next order is accepted but its reply is lost
        self.cancels: list = []
        self.sent: list = []                  # every payload the app sent
        self._ids = itertools.count(1)

    # ---- clock ---------------------------------------------------------------------------------------------
    def start_session(self, day: str) -> None:
        """A new trading day: yesterday's T1 settles, yesterday's CNC buys become T1, yesterday's orders move to
        the order history, and the start-of-day cash is fixed."""
        if self.day is not None:
            self.end_session()
        for s, q in self.t1.items():
            self.demat[s] = self.demat.get(s, 0) + q
        self.t1 = {}
        for s, t in self.today.items():
            net = t['buy'] - t['sell']
            if net > 0:
                self.t1[s] = self.t1.get(s, 0) + net
            elif net < 0:                     # sold out of holdings: settled shares first, then T1
                left = -net
                take = min(left, self.demat.get(s, 0))
                self.demat[s] = self.demat.get(s, 0) - take
                left -= take
                if left:
                    self.t1[s] = self.t1.get(s, 0) - left
        self.demat = {s: q for s, q in self.demat.items() if q > 0}
        self.t1 = {s: q for s, q in self.t1.items() if q > 0}
        self.today, self.intraday_rows = {}, []
        self.day = day
        self.sod_cash = self.cash
        self.edis = set()                     # eDIS authorisations last one day

    def close_book(self, status: int = 7) -> None:
        """The exchange ends the session (15:30): DAY orders still pending become Expired (7) right away (the Get Orders
        docs list 7 = Expired), so the app reads them after the close as no longer pending. status=1 models FYERS
        showing them as Canceled instead - which the app must treat as the owner's cancel (never resent). Which code a
        real account shows is unverified."""
        for o in self.book.values():
            if o['status'] == 6:
                o['status'], o['message'] = status, 'Order expired at the end of the day'

    def end_session(self) -> None:
        for o in self.book.values():
            if o['status'] == 6:
                o['status'], o['message'] = 1, 'Cancelled by the exchange at the end of the day'
            self.history.append(dict(o, day=self.day))
        self.book = {}

    # ---- helpers -------------------------------------------------------------------------------------------
    def held(self, sym: str) -> int:
        t = self.today.get(sym) or {'buy': 0, 'sell': 0}
        return self.demat.get(sym, 0) + self.t1.get(sym, 0) + t['buy'] - t['sell']

    def _open(self, sym):
        return (self.prices.get(sym) or {}).get(self.day, (None, None))[0]

    def _fill(self, o):
        px = self._open(o['symbol'])
        t = self.today.setdefault(o['symbol'], {'buy': 0, 'sell': 0, 'bv': 0.0, 'sv': 0.0})
        if o['side'] == 1:
            t['buy'] += o['qty']; t['bv'] += o['qty'] * px
            self.cash -= o['qty'] * px
        else:
            t['sell'] += o['qty']; t['sv'] += o['qty'] * px
            self.cash += o['qty'] * px
        o.update(status=2, filledQty=o['qty'], tradedPrice=px)

    def release(self, sym: str) -> None:
        """The circuit opens: pending orders in `sym` fill now."""
        self.stuck.discard(sym)
        for o in self.book.values():
            if o['symbol'] == sym and o['status'] == 6:
                self._fill(o)

    # ---- SDK surface -----------------------------------------------------------------------------------------
    def place_order(self, data: dict) -> dict:
        self.sent.append(dict(data))
        assert data.get('productType') in ('CNC', 'INTRADAY'), data
        oid = f'26{next(self._ids):010d}'
        o = {'id': oid, 'symbol': data['symbol'], 'qty': int(data['qty']), 'side': int(data['side']),
             'productType': data['productType'], 'type': int(data['type']), 'status': 6, 'filledQty': 0,
             'tradedPrice': 0, 'orderTag': f"1:{data['orderTag']}" if data.get('orderTag') else '',
             'limitPrice': data.get('limitPrice'), 'stopPrice': data.get('stopPrice'), 'message': ''}
        self.book[oid] = o
        px = self._open(o['symbol'])
        if data['productType'] == 'CNC' and o['side'] == -1:
            if not self.ddpi and o['symbol'] not in self.edis:
                o.update(status=5, message='RMS: eDIS authorisation required (no DDPI)')
            elif self.held(o['symbol']) < o['qty']:
                o.update(status=5, message='RMS: insufficient holdings for a CNC sell')
        elif o['side'] == 1 and (px is None or self.cash < o['qty'] * px):
            o.update(status=5, message='RMS: insufficient funds')
        if o['status'] == 6 and px is not None and o['symbol'] not in self.stuck:
            self._fill(o)
        if o['symbol'] in self.lose_reply:
            self.lose_reply.discard(o['symbol'])
            raise ConnectionError('read timed out')          # the order exists; its reply never arrives
        return {'s': 'ok', 'code': 1101, 'id': oid}

    def manual_order(self, symbol: str, side: str, qty: int) -> str:
        """The owner trading by hand in FYERS (no app tag)."""
        return self.place_order({'symbol': symbol, 'qty': qty, 'type': 2, 'side': 1 if side == 'BUY' else -1,
                                 'productType': 'CNC', 'validity': 'DAY'})['id']

    def cancel_order(self, data: dict) -> dict:
        self.cancels.append(data.get('id'))
        o = self.book.get(data.get('id'))
        if o and o['status'] == 6:
            o['status'] = 1
        return {'s': 'ok', 'id': data.get('id')}

    def orderbook(self) -> dict:
        return {'s': 'ok', 'orderBook': [dict(o) for o in self.book.values()]}

    def holdings(self) -> dict:
        rows = []
        for s, q in sorted(self.demat.items()):
            sold = min(q, max(0, (self.today.get(s) or {}).get('sell', 0)))
            rows.append({'symbol': s, 'quantity': q, 'remainingQuantity': q - sold, 'qty_t1': 0, 'holdingType': 'HLD'})
        for s, q in sorted(self.t1.items()):
            quantity = q if self.t1_style == 'quantity' else 0
            rows.append({'symbol': s, 'quantity': quantity, 'remainingQuantity': quantity, 'qty_t1': q,
                         'holdingType': 'T1'})
        return {'s': 'ok', 'holdings': rows}

    def positions(self) -> dict:
        rows = list(self.intraday_rows)
        for s, t in sorted(self.today.items()):
            net = t['buy'] - t['sell']
            ltp = (self.prices.get(s) or {}).get(self.day, (0, 0))[1]
            rows.append({'symbol': s, 'productType': 'CNC', 'netQty': net, 'qty': abs(net), 'ltp': ltp,
                         'buyAvg': t['bv'] / t['buy'] if t['buy'] else 0, 'sellAvg': t['sv'] / t['sell'] if t['sell'] else 0,
                         'realized_profit': 0.0, 'unrealized_profit': 0.0})
        return {'s': 'ok', 'netPositions': rows}

    def funds(self) -> dict:
        return {'s': 'ok', 'fund_limit': [
            {'id': 1, 'title': 'Total Balance', 'equityAmount': self.cash},
            {'id': 3, 'title': 'Clear Balance', 'equityAmount': self.cash},
            {'id': 9, 'title': 'Limit at start of the day', 'equityAmount': self.sod_cash},
            {'id': 10, 'title': 'Available Balance', 'equityAmount': self.cash}]}

    def orderhistory(self, data: dict) -> dict:
        text = {2: 'Executed', 5: 'Rejected', 1: 'Cancelled', 6: 'Pending'}
        rows = [{'id_fyers': o['id'], 'status': text[o['status']], 'tradedQty': o['filledQty'],
                 'traded_price': o['tradedPrice']}
                for o in self.history if o['symbol'] == data.get('symbol')
                and data.get('from_date', '') <= o['day'] <= data.get('to_date', '9999')]
        return {'s': 'ok', 'data': rows}

    def tradebook(self) -> dict:
        return {'s': 'ok', 'tradeBook': [
            {'orderNumber': o['id'], 'symbol': o['symbol'], 'side': o['side'], 'tradedQty': o['filledQty'],
             'tradePrice': o['tradedPrice'], 'productType': o['productType'], 'orderTag': o['orderTag']}
            for o in self.book.values() if o['status'] == 2]}
