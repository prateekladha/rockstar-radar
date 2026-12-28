"""Swing end-to-end harness: every swing mode over several REAL calendar days, against a fake FYERS account
(tests/fake_fyers_cnc.py: CNC vs INTRADAY, holdings with T1 / T+1 settlement, DDPI/eDIS, circuits, lost replies, hand
trades). The app's real code runs end to end - model step + order generation (swing.recompute), the morning capital
figure (capital.refresh_all reading FYERS funds), the execution passes (swing_orders.run_execution), the broker
parsers (server/broker_orders.py), the Swing page (user_view) - only the SDK object and the clock are fake.

Calendar (the app's real NSE list, nothing patched):
    Thu 2026-12-24  decision on the close (16:20 job)       Fri 2026-12-25  Christmas - NSE closed
    Sat/Sun 26-27   weekend                                 Mon 2026-12-28  FILL DAY
    Tue 29 .. Thu 31                                        Fri 2027-01-01  a 2027 day, run as if NSE's 2027 list
                                                                            were missing: live swing refused
Users:
    AUTO   live, Auto, 50 % share, DDPI on, T1 shares reported only in qty_t1
    SEMI   live, Semi, 40 % share, NO DDPI, holds S039 (leaves the list) -> its sell is rejected (eDIS needed)
    PAPER  paper, Auto, 100 % share
    OFF    live, swing Off ('manual', the default) -> never an order
    MANUAL live, Manual ('advise'): advice rows only; the owner places ONE share of one buy through the app (the
           one-share test), and adopts a delivery trade he made by hand in FYERS
"""
import json
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server import broker_orders as bo
from server import capital, swing, swing_orders
from server.models import AccountDay, Base, Household, Order, Settings, SwingBars, SwingOrder, User

from tests.fake_fyers_cnc import FakeCncFyers as FakeFyers

IST = timezone(timedelta(hours=5, minutes=30))
DECIDE, HOLIDAY, FILL = '2026-12-24', '2026-12-25', '2026-12-28'
SESSIONS = ['2026-12-28', '2026-12-29', '2026-12-30', '2026-12-31', '2027-01-01']
PASSES = ['09:20', '09:23', '09:26', '09:29', '09:32', '11:00', '15:00', '15:33']


def trading_days(end: str, n: int) -> list:
    from radar.utils import is_market_day
    out, d = [], date.fromisoformat(end)
    while len(out) < n:
        if is_market_day(d):
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out[::-1]


class Clock:
    def __init__(self):
        self.t = None

    def set(self, day, hhmm):
        h, m = map(int, hhmm.split(':'))
        self.t = datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=IST)
        return self.t

    def __call__(self):
        return self.t


class SwingHarness(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        self.db.add(Household(name='h')); self.db.commit()
        self.clock = Clock()
        # ---- market data: 300 sessions to the last harness day; 40 trending stocks + the index ----------------------
        self.days = trading_days('2027-01-01', 300)
        self.bars = {swing.BENCH: self._series(20000, 0.05, 1e9)}
        for i in range(40):
            self.bars[f'NSE:S{i:03d}-EQ'] = self._series(100 + 10 * i, 0.30 - i * 0.004, 1e6 * (200 - i))
        self.prices = {s: {r[0]: (r[1], r[4]) for r in rows} for s, rows in self.bars.items()}
        # ---- the fake broker accounts -----------------------------------------------------------------------------
        tag = uuid.uuid4().hex[:6]                      # own app ids: no shared pacer / breaker with other tests
        self.app = {'auto': f'APPA{tag}-200', 'semi': f'APPS{tag}-200', 'off': f'APPO{tag}-200',
                    'man': f'APPM{tag}-200'}
        self.fy = {self.app['auto']: FakeFyers(self.prices, 1_000_000, ddpi=True, t1_style='qty_t1'),
                   self.app['semi']: FakeFyers(self.prices, 1_000_000, ddpi=False, t1_style='quantity'),
                   self.app['off']: FakeFyers(self.prices, 1_000_000),
                   self.app['man']: FakeFyers(self.prices, 1_000_000)}
        self.auto = self._user('live', 'auto', 50, 'auto')
        self.semi = self._user('live', 'semi', 40, 'semi')
        self.paper = self._user('paper', 'auto', 100, None, capital=1_000_000)
        self.off = self._user('live', 'manual', 30, 'off')
        self.man = self._user('live', 'advise', 30, 'man')
        # SEMI already holds 10 x S039 bought by the app (it drops out of the list at this rebalance)
        self.out = 'NSE:S039-EQ'
        self.db.add(SwingOrder(user_id=self.semi.id, day='2026-11-02', fill_day='2026-11-03', symbol=self.out,
                               side='BUY', qty=10, status='filled', mode='live', fill_price=150.0, filled_qty=10,
                               filled_at=datetime(2026, 11, 3, 4, 0), cost=20.0))
        self.db.commit()
        self.fy[self.app['semi']].demat[self.out] = 10
        self.alerts = []
        creds = {self.auto.id: self.app['auto'], self.semi.id: self.app['semi'], self.off.id: self.app['off'],
                 self.man.id: self.app['man']}
        uni = [s for s in self.bars if s != swing.BENCH]
        for p in (patch('radar.utils.now_ist', side_effect=self.clock),
                  patch('server.order_engine._live_creds',
                        side_effect=lambda db, u: (creds[u.id], 'TOK') if u and u.id in creds else (None, None)),
                  patch.object(bo, '_model', side_effect=lambda app_id, token: self.fy[app_id]),
                  patch.object(bo, '_valkey_client', return_value=None),
                  patch.object(swing, 'universe_symbols', return_value=uni),
                  patch('server.notifications.notify_trade_alert',
                        side_effect=lambda db, u, text: self.alerts.append((u.id, text)) or True),
                  patch('server.notifications.notify_swing_awaiting',
                        side_effect=lambda db, u, **k: self.alerts.append((u.id, f'awaiting {k}')) or True)):
            p.start(); self.addCleanup(p.stop)
        capital._FAILED.clear()

    # ---- helpers ------------------------------------------------------------------------------------------------
    def _series(self, start, pct, vol):
        rows, px = [], start
        for d in self.days:
            o = px; px = px * (1 + pct / 100)
            rows.append([d, o, max(o, px) * 1.001, min(o, px) * 0.999, px, vol])
        return rows

    def _user(self, mode, exec_mode, share, app, capital=500000):
        n = self.db.query(User).count() + 1
        u = User(household_id=1, email=f'h{n}@x', trading_mode=mode)
        self.db.add(u); self.db.commit()
        self.db.add(Settings(user_id=u.id, data={'swing_exec_mode': exec_mode, 'swing_share_pct': share,
                                                 'capital_inr': capital})); self.db.commit()
        self.db.refresh(u)
        return u

    def store_bars(self, upto):
        for s, rows in self.bars.items():
            row = self.db.get(SwingBars, s) or SwingBars(symbol=s)
            row.bars = json.dumps([r for r in rows if r[0] <= upto])
            self.db.add(row)
        self.db.commit()

    def session_open(self, day):
        for f in self.fy.values():
            f.start_session(day)
        self.clock.set(day, '09:05')
        capital.refresh_all(self.db, {})                # the morning figure from FYERS "Limit at start of the day"

    def run_pass(self, day, hhmm):
        return swing_orders.run_execution(self.db, now=self.clock.set(day, hhmm))

    def evening(self, day):
        self.store_bars(day)
        self.clock.set(day, '16:20')
        return swing.recompute(self.db, day)

    def mine(self, u, **kw):
        q = self.db.query(SwingOrder).filter(SwingOrder.user_id == u.id, SwingOrder.day == DECIDE)
        for k, v in kw.items():
            q = q.filter(getattr(SwingOrder, k) == v)
        return q.order_by(SwingOrder.id).all()

    # ---- the run ------------------------------------------------------------------------------------------------
    def test_all_modes_over_a_holiday_weekend_and_a_week(self):
        fa, fs, fo = self.fy[self.app['auto']], self.fy[self.app['semi']], self.fy[self.app['off']]
        target_hint = 'NSE:S000-EQ'                      # the strongest stock: in the target list
        # ---------------- Thu 24: decision day -------------------------------------------------------------------
        self.session_open(DECIDE)
        out = self.run_pass(DECIDE, '09:20')                                     # no orders: only SEMI's daily
        self.assertEqual((out['sent'], out['broker_checks']), (0, 1))           # broker check (it holds S039)
        self.assertEqual(self.run_pass(DECIDE, '09:23'), {'idle': True})        # once a day: idle after it
        self.evening(DECIDE)
        pf = swing._get(self.db, 'portfolio')
        self.assertEqual(pf['pending']['decided'], DECIDE)
        auto_orders, semi_orders = self.mine(self.auto), self.mine(self.semi)
        self.assertEqual({(o.status, o.mode, o.fill_day) for o in auto_orders}, {('queued', 'live', FILL)})  # holiday +
        self.assertEqual(len(auto_orders), 20)                                                              # weekend
        self.assertEqual({o.status for o in semi_orders}, {'awaiting'})
        self.assertIn((self.out, 'SELL'), {(o.symbol, o.side) for o in semi_orders})
        self.assertEqual({o.mode for o in self.mine(self.paper)}, {'paper'})
        self.assertEqual(self.mine(self.off), [])                                # swing Off: nothing, ever
        self.assertEqual({o.status for o in self.mine(self.man)}, {'advice'})   # Manual: advice only
        self.assertTrue(any('awaiting' in t for uid, t in self.alerts if uid == self.semi.id))
        self.clock.set(DECIDE, '18:00')
        for o in semi_orders:                                                    # the owner confirms everything
            swing_orders.confirm(self.db, self.semi, o.id, now=self.clock.t)
        # ---------------- Fri 25 (Christmas) and the weekend: the market is shut -----------------------------------
        for d in (HOLIDAY, '2026-12-26', '2026-12-27'):
            out = self.run_pass(d, '09:25')
            self.assertFalse(out.get('sent') or out.get('synced'), (d, out))
        self.assertEqual(fa.sent + fs.sent, [])
        # ---------------- Mon 28: fill day -------------------------------------------------------------------------
        fa.stuck.add(target_hint)                        # S000 sits at its upper circuit all day for AUTO
        b_lost = [o for o in self.mine(self.auto, side='BUY') if o.symbol != target_hint][0]
        fa.lose_reply.add(b_lost.symbol)                 # one buy reaches FYERS but its reply is lost
        self.session_open(FILL)
        fa.intraday_rows.append({'symbol': 'NSE:S001-EQ', 'productType': 'INTRADAY', 'netQty': 50, 'ltp': 100.0,
                                 'realized_profit': 0.0, 'unrealized_profit': 25.0})   # an intraday trade, same stock
        fm = self.fy[self.app['man']]
        one = self.mine(self.man, side='BUY')[0]
        for hhmm in PASSES:
            if hhmm == '15:33':
                fa.close_book(7)                         # FYERS shows the circuit-stuck order Expired (7) after 15:30
            if hhmm == '11:00':                          # MANUAL: the one-share test through the app
                self.assertEqual(fm.sent, [])            # nothing sent until the owner's tap
                o = swing_orders.place_advice(self.db, self.man, one.id, qty=1, now=self.clock.set(FILL, '10:58'))
                self.assertEqual((o.status, len(fm.sent)), ('placed', 1), o.error)   # sent at once
            self.run_pass(FILL, hhmm)
        # AUTO: every buy went out as CNC MARKET DAY, tagged sw<id>
        self.assertTrue(fa.sent and all(p['productType'] == 'CNC' and p['type'] == 2 and p['validity'] == 'DAY'
                                        and p['orderTag'].startswith('sw') for p in fa.sent))
        st = {o.symbol: o for o in self.mine(self.auto)}
        self.assertEqual(st[b_lost.symbol].status, 'filled')                    # found by its tag; never sent twice
        self.assertEqual(sum(1 for p in fa.sent if p['symbol'] == b_lost.symbol), 1)
        self.assertEqual((st[target_hint].status, st[target_hint].fill_day), ('queued', SESSIONS[1]))   # carried
        self.assertIn('ended unfilled', st[target_hint].note)
        filled = [o for o in self.mine(self.auto) if o.status == 'filled']
        self.assertTrue(all(o.cost and o.cost > 0 for o in filled))             # delivery charges booked
        # intraday never sees the CNC rows; delivery holdings never see the intraday row
        self.assertEqual(bo.fetch_positions(self.app['auto'], 'TOK'), {'S001': unittest.mock.ANY})
        self.assertEqual(bo.fetch_positions(self.app['auto'], 'TOK')['S001']['net_qty'], 50)
        dh = bo.fetch_delivery_holdings(self.app['auto'], 'TOK')
        self.assertEqual(dh.get('NSE:S001-EQ'), st['NSE:S001-EQ'].filled_qty)   # the CNC buy only, not the 50
        self.assertEqual(self.db.query(Order).count(), 0)                       # the intraday table is untouched
        # SEMI (no DDPI): the sell is rejected in the order book -> one alert; the buys are held back, then expire
        sell = self.mine(self.semi, side='SELL')[0]
        self.assertEqual(sell.status, 'rejected')
        self.assertEqual(len([t for uid, t in self.alerts if uid == self.semi.id and 'rejected by FYERS' in t]), 1)
        self.assertEqual({o.status for o in self.mine(self.semi, side='BUY')}, {'expired'})
        self.assertFalse([p for p in fs.sent if p['side'] == 1])                # not one buy was sent
        self.assertEqual(fo.sent, [])                                            # Off: nothing
        self.assertEqual((fm.sent[0]['productType'], fm.sent[0]['qty'], fm.sent[0]['orderTag']), ('CNC', 1, f'sw{one.id}'))
        self.db.refresh(o)
        self.assertEqual((o.status, o.filled_qty), ('filled', 1))
        self.assertTrue(o.cost > 0)
        self.assertEqual({x.status for x in self.mine(self.man) if x.id != one.id}, {'advice'})   # carried, not sent
        self.assertEqual(len(fm.sent), 1)
        # PAPER fills at the Monday open after the evening job
        self.evening(FILL)
        pp = self.mine(self.paper)
        self.assertEqual({o.status for o in pp}, {'filled'})
        self.assertEqual({o.fill_price for o in pp if o.symbol == target_hint},
                         {self.prices[target_hint][FILL][0]})
        # ---------------- Tue 29: T1 day; the circuit opens; the carried buy fills ---------------------------------
        fa.stuck.discard(target_hint)                    # the circuit opens
        self.session_open(SESSIONS[1])
        acct = self.db.query(AccountDay).filter_by(user_id=self.auto.id, day=SESSIONS[1]).one()
        held = swing_orders.holdings(self.db, self.auto.id, 'live')
        self.assertGreater(acct.swing_value, 0)                                  # T1 shares counted (qty_t1 rows)
        self.assertEqual(len(held), 19)
        for hhmm in PASSES:
            self.run_pass(SESSIONS[1], hhmm)
        st0 = self.mine(self.auto, symbol=target_hint)[0]
        self.assertEqual(st0.status, 'filled', st0.error)
        self.assertEqual(len(swing_orders.holdings(self.db, self.auto.id, 'live')), 20)
        view = swing_orders.user_view(self.db, self.auto)
        self.assertEqual(view['sold_outside'], [])                               # T1 + newest fills: nothing "missing"
        self.assertEqual(len(view['holdings']), 20)
        # the app's ledger matches the broker share for share
        dh = bo.fetch_delivery_holdings(self.app['auto'], 'TOK')
        for sym, h in swing_orders.holdings(self.db, self.auto.id, 'live').items():
            self.assertEqual(dh.get(sym), h['qty'], sym)
        # MANUAL: the owner buys 2 shares by hand in FYERS and picks that trade to count as swing
        fm.manual_order('NSE:S025-EQ', 'BUY', 2)
        self.clock.set(SESSIONS[1], '12:00')
        got = swing_orders.adoptable(self.db, self.man)
        self.assertEqual([(x['symbol'], x['side'], x['qty']) for x in got], [('NSE:S025-EQ', 'BUY', 2)])
        swing_orders.adopt(self.db, self.man, 'NSE:S025-EQ', 'BUY')
        self.assertEqual(swing_orders.holdings(self.db, self.man.id, 'live')['NSE:S025-EQ']['qty'], 2)
        self.assertEqual(swing_orders.adoptable(self.db, self.man), [])
        # ---------------- Wed 30: the owner sells 3 shares of one stock by hand in FYERS ---------------------------
        self.session_open(SESSIONS[2])
        self.run_pass(SESSIONS[2], '09:20')                                      # the day's broker check (before)
        hand = sorted(held)[1]
        fa.manual_order(hand, 'SELL', 3)
        sent_before = len(fa.sent)
        for hhmm in PASSES[1:]:
            self.run_pass(SESSIONS[2], hhmm)
        # ---------------- Thu 31: the daily broker check sees it ---------------------------------------------------
        self.session_open(SESSIONS[3])
        for hhmm in PASSES:
            self.run_pass(SESSIONS[3], hhmm)
        view = swing_orders.user_view(self.db, self.auto)
        app_qty = swing_orders.holdings(self.db, self.auto.id, 'live')[hand]['qty']
        self.assertEqual(view['sold_outside'], [{'symbol': hand, 'app_qty': app_qty, 'broker_qty': app_qty - 3}])
        self.assertEqual(len(fa.sent), sent_before)                              # no app order sold or re-bought it
        self.assertEqual(fa.cancels, [])                                         # the owner's orders: never cancelled
        # ---------------- Fri 2027-01-01, as if NSE's 2027 list were not loaded -> live swing refuses -------------
        # (the 2027 list IS loaded since 22 Dec 2026; the refusal for a year without one must still hold)
        self.db.add(SwingOrder(user_id=self.auto.id, day=SESSIONS[3], fill_day=SESSIONS[4], symbol='NSE:S030-EQ',
                               side='BUY', qty=1, ref_price=100.0, status='queued', mode='live'))
        self.db.commit()
        from radar import utils as radar_utils
        with patch.object(radar_utils, '_HOLIDAY_YEARS_COMPLETE', {2026}):
            self.session_open(SESSIONS[4])
            n_sent = len(fa.sent)
            self.run_pass(SESSIONS[4], '09:25')
        self.assertEqual(len(fa.sent), n_sent)
        q = self.db.query(SwingOrder).filter_by(user_id=self.auto.id, fill_day=SESSIONS[4]).one()
        self.assertIn('no NSE holiday calendar for 2027', q.error)
        # ---------------- money: the ledger, the charges and the capital split agree ------------------------------
        led = swing_orders.holdings(self.db, self.auto.id, 'live')
        spent = sum(o.filled_qty * o.fill_price for o in self.mine(self.auto) if o.status == 'filled')
        self.assertAlmostEqual(spent, sum(h['qty'] * h['avg'] for h in led.values()), places=2)
        self.assertLessEqual(spent, 0.5 * 1_000_000 + 0.01)                     # never past the 50 % share
        self.assertGreaterEqual(fa.cash, 0)
        man = swing_orders.holdings(self.db, self.man.id, 'live')                # MANUAL's ledger = its FYERS shares
        dm = bo.fetch_delivery_holdings(self.app['man'], 'TOK')
        self.assertEqual({k: v['qty'] for k, v in man.items()}, dm)
