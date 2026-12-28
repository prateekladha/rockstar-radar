"""Swing stages 2-3: each user's own swing orders (server/swing_orders.py) - generation from the model's
rebalance, paper fills at the next open, semi confirm/skip/expiry, live CNC execution (broker mocked), the
model reset at ₹10 lakh, and the CNC order payload."""
import json
import math
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server import swing, swing_orders
from server.broker_orders import fetch_order_history as REAL_HISTORY, fetch_delivery_holdings as REAL_DELIVERY
from server.models import Base, Household, Order, Settings, SwingBars, SwingOrder, User

IST = timezone(timedelta(hours=5, minutes=30))


def days(n, start=date(2025, 1, 1)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def series(dd, start, daily_pct, vol=1e6):
    rows, px = [], start
    for d in dd:
        o = px; px = px * (1 + daily_pct / 100)
        rows.append([d, o, max(o, px) * 1.001, min(o, px) * 0.999, px, vol])
    return rows


def at(day, hhmm):
    h, m = map(int, hhmm.split(':'))
    return datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=IST)


class Base_(unittest.TestCase):
    D = 260

    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        for p in (patch('radar.utils.is_market_day', side_effect=lambda d=None: d.weekday() < 5),
                  patch.object(swing_orders, 'calendar_known', return_value=True)):   # test dates are in 2025
            p.start(); self.addCleanup(p.stop)
        self.dd = days(300)
        self.bars = {swing.BENCH: series(self.dd, 20000, 0.05)}
        for i in range(40):
            self.bars[f'NSE:S{i:03d}-EQ'] = series(self.dd, 100 + 10 * i, 0.30 - i * 0.004, vol=1e6 * (200 - i))
        self.day = self.dd[self.D]
        self.fill = self.dd[self.D + 1]
        self.store(self.D)
        self.pf = swing.step_portfolio(None, self._cut(self.D), self.day)       # decides 20 buys on day D
        self.hh = self.db.add(Household(name='h')) or None
        self.db.commit()

    def _cut(self, i):
        return {s: [r for r in rows if r[0] <= self.dd[i]] for s, rows in self.bars.items()}

    def store(self, i):
        for s, rows in self._cut(i).items():
            row = self.db.get(SwingBars, s) or SwingBars(symbol=s)
            row.bars = json.dumps(rows)
            self.db.add(row)
        self.db.commit()

    def user(self, mode, exec_mode='semi', capital=1000000, share=100):
        """A user whose ONE account is `capital` (paper: the capital setting; live: the morning AccountDay
        figure for the test days) with `share` % of it for swing."""
        n = self.db.query(User).count() + 1
        u = User(household_id=1, email=f'u{n}@x', trading_mode=mode)
        self.db.add(u); self.db.commit()
        data = {} if exec_mode is None else {'swing_exec_mode': exec_mode, 'swing_share_pct': share, 'capital_inr': capital}
        self.db.add(Settings(user_id=u.id, data=data)); self.db.commit()
        self.db.refresh(u)
        if mode == 'live':
            for d in self.dd[self.D:self.D + 6]:
                self.account(u, d, capital, share=share)
        return u

    def account(self, u, day, total, swing_value=0.0, share=100, reserved=None):
        """The morning figure capital.refresh_all would have stored for a live account (same arithmetic as
        capital.compute: target = share x total, reserved = target - swing value, intraday = cash - reserved)."""
        from server.models import AccountDay
        row = self.db.query(AccountDay).filter_by(user_id=u.id, day=day, mode='live').first() or \
            AccountDay(user_id=u.id, day=day, mode='live')
        cash = total - swing_value
        target = total * share / 100.0
        res = max(0.0, target - swing_value) if reserved is None else reserved
        row.source, row.cash_sod, row.swing_value, row.swing_cost = 'test', cash, swing_value, swing_value
        row.total, row.swing_share_pct, row.swing_target, row.swing_reserved = total, share, target, res
        row.intraday = max(0.0, cash - res)
        self.db.add(row); self.db.commit()

    def held(self, u, sym, qty, mode='paper', price=100.0):
        self.db.add(SwingOrder(user_id=u.id, day='2025-01-02', fill_day='2025-01-03', symbol=sym, side='BUY',
                               qty=qty, status='filled', mode=mode, fill_price=price, filled_qty=qty,
                               filled_at=datetime(2025, 1, 3)))
        self.db.commit()

    def orders(self, u, **kw):
        q = self.db.query(SwingOrder).filter(SwingOrder.user_id == u.id, SwingOrder.day == self.day)
        for k, v in kw.items():
            q = q.filter(getattr(SwingOrder, k) == v)
        return q.order_by(SwingOrder.id).all()

    def gen(self, hhmm='17:00', day=None):
        return swing_orders.generate_orders(self.db, self.pf, now=at(day or self.day, hhmm))


class GenerationTest(Base_):
    def test_only_semi_and_auto_users_get_orders_sized_from_swing_capital(self):
        semi, auto, manual, unset = self.user('paper', 'semi'), self.user('paper', 'auto'), \
            self.user('paper', 'manual'), self.user('paper', None)
        self.assertEqual(self.gen(), 40)
        a = self.orders(semi)
        self.assertEqual((len(a), {o.status for o in a}, {o.side for o in a}), (20, {'awaiting'}, {'BUY'}))
        self.assertEqual({o.status for o in self.orders(auto)}, {'queued'})
        self.assertEqual((self.orders(manual), self.orders(unset)), ([], []))     # nothing unless switched on
        for o in a:
            close = [r for r in self.bars[o.symbol] if r[0] == self.day][0][4]
            self.assertEqual(o.qty, math.floor(1000000 / swing.SLOTS / close))
            self.assertEqual((o.ref_price, o.fill_day, o.mode), (close, self.fill, 'paper'))
        self.assertEqual(sorted(o.symbol for o in a), sorted(self.pf['pending']['buy']))

    def test_idempotent_per_user_per_decision_day(self):
        u = self.user('paper', 'auto')
        self.assertEqual(self.gen(), 20)
        self.assertEqual(self.gen('20:00'), 0)
        self.assertEqual(len(self.orders(u)), 20)

    def test_not_prepared_once_the_fill_days_open_has_passed(self):
        self.user('paper', 'semi')
        self.assertEqual(self.gen('09:16', day=self.fill), 0)
        self.assertEqual(self.gen('08:00', day=self.fill), 20)                    # before the open: still fine

    def test_sells_only_what_is_held_in_that_mode_and_skips_buying_what_is_held(self):
        u = self.user('paper', 'semi', capital=500000)
        target = swing_orders._target(self.pf)
        keep = target[0]
        out = 'NSE:S039-EQ'
        self.assertNotIn(out, target)
        self.held(u, keep, 5)
        self.held(u, out, 7)
        self.held(u, 'NSE:S038-EQ', 3, mode='live')                               # a LIVE holding: never sold by paper
        self.gen()
        sells = self.orders(u, side='SELL')
        self.assertEqual([(o.symbol, o.qty) for o in sells], [(out, 7)])
        buys = self.orders(u, side='BUY')
        self.assertNotIn(keep, [o.symbol for o in buys])
        self.assertEqual(len(buys), len(target) - 1)
        o = buys[0]
        fig, _ = swing_orders.account_figure(self.db, u)                       # paper: capital - swing cost + swing value
        self.assertEqual(o.qty, math.floor(fig['total'] / swing.SLOTS / o.ref_price))

    def test_a_carried_over_fill_is_not_a_new_decision(self):
        self.user('paper', 'auto')
        self.pf['pending']['tries'] = 1
        self.assertEqual(self.gen(), 0)


class PaperFillTest(Base_):
    def test_paper_orders_fill_at_the_next_open_with_cost(self):
        u = self.user('paper', 'auto')
        self.gen()
        self.assertEqual(swing_orders.fill_paper(self.db), 0)                      # no bar for the fill day yet
        self.store(self.D + 1)
        swing_orders.fill_paper(self.db)
        for o in self.orders(u):
            opn = [r for r in self.bars[o.symbol] if r[0] == self.fill][0][1]
            self.assertEqual((o.status, o.fill_price, o.filled_qty), ('filled', opn, o.qty))
            self.assertAlmostEqual(o.cost, round(o.qty * opn * 0.0025, 2))
        h = swing_orders.holdings(self.db, u.id, 'paper')
        self.assertEqual(len(h), 20)

    def test_recompute_prepares_then_fills_end_to_end(self):
        u = self.user('paper', 'auto')
        uni = [s for s in self.bars if s != swing.BENCH]
        with patch.object(swing, 'universe_symbols', return_value=uni), \
             patch.object(swing_orders, '_now', return_value=at(self.day, '16:20')):
            with patch.object(swing, 'final_day_cutoff', return_value=self.day):
                swing.recompute(self.db)
            self.assertEqual({o.status for o in self.orders(u)}, {'queued'})
            self.store(self.D + 1)
            with patch.object(swing, 'final_day_cutoff', return_value=self.fill):
                swing.recompute(self.db)
        pf = swing._get(self.db, 'portfolio')
        mine = {o.symbol: o.fill_price for o in self.orders(u)}
        self.assertEqual({o.status for o in self.orders(u)}, {'filled'})
        self.assertEqual(mine, {h['symbol']: h['entry'] for h in pf['holdings']})  # same open as the model's fill
        self.assertEqual(self.db.query(Order).count(), 0)                         # the intraday table is untouched

    def test_a_sell_of_something_no_longer_held_is_cancelled(self):
        u = self.user('paper', 'auto')
        self.db.add(SwingOrder(user_id=u.id, day=self.day, fill_day=self.fill, symbol='NSE:S001-EQ', side='SELL',
                               qty=5, status='queued', mode='paper'))
        self.db.commit()
        self.store(self.D + 1)
        swing_orders.fill_paper(self.db)
        self.assertEqual(self.orders(u)[0].status, 'cancelled')


class SemiTest(Base_):
    def setUp(self):
        super().setUp()
        self.u = self.user('paper', 'semi')
        self.gen()
        self.a, self.b = self.orders(self.u)[:2]

    def test_confirm_queues_and_skip_skips_owner_only(self):
        other = self.user('paper', 'semi')
        with self.assertRaises(swing_orders.SwingError) as e:
            swing_orders.confirm(self.db, other, self.a.id, now=at(self.day, '18:00'))
        self.assertEqual(e.exception.status, 404)
        o = swing_orders.confirm(self.db, self.u, self.a.id, now=at(self.day, '18:00'))
        self.assertEqual((o.status, o.fill_day), ('queued', self.fill))
        with self.assertRaises(swing_orders.SwingError):                           # only an awaiting one
            swing_orders.confirm(self.db, self.u, self.a.id, now=at(self.day, '18:00'))
        self.assertEqual(swing_orders.skip(self.db, self.u, self.b.id).status, 'skipped')
        with self.assertRaises(swing_orders.SwingError):
            swing_orders.skip(self.db, self.u, self.b.id)

    def test_a_paper_confirm_after_the_open_fills_at_the_next_open(self):
        o = swing_orders.confirm(self.db, self.u, self.a.id, now=at(self.fill, '11:00'))
        self.assertEqual((o.status, o.fill_day), ('queued', self.dd[self.D + 2]))

    def test_unconfirmed_orders_expire_at_15_on_the_fill_day(self):
        self.assertEqual(swing_orders.expire_due(self.db, at(self.fill, '14:59')), 0)
        self.assertEqual(swing_orders.expire_due(self.db, at(self.fill, '15:00')), 20)
        self.assertEqual({o.status for o in self.orders(self.u)}, {'expired'})

    def test_confirm_after_the_deadline_is_refused(self):
        with self.assertRaises(swing_orders.SwingError):
            swing_orders.confirm(self.db, self.u, self.a.id, now=at(self.fill, '15:01'))
        self.db.refresh(self.a)
        self.assertEqual(self.a.status, 'expired')

    def test_confirm_refused_when_the_account_mode_changed_or_swing_is_off(self):
        self.u.trading_mode = 'live'; self.db.commit()
        with self.assertRaises(swing_orders.SwingError):
            swing_orders.confirm(self.db, self.u, self.a.id, now=at(self.day, '18:00'))
        self.db.refresh(self.a)
        self.assertEqual(self.a.status, 'cancelled')                              # never fired as a live order
        self.u.trading_mode = 'paper'
        self.u.settings.data = {'swing_exec_mode': 'manual'}; self.db.commit()
        with self.assertRaises(swing_orders.SwingError):
            swing_orders.confirm(self.db, self.u, self.b.id, now=at(self.day, '18:00'))

    def test_api_routes(self):
        from server.routers import swing as r
        out = r.my_swing(user=self.u, db=self.db)
        self.assertEqual((out['exec_mode'], out['share_pct'], out['awaiting']), ('semi', 100.0, 20))
        self.assertEqual((out['account']['total'], out['account']['swing_target']), (1000000.0, 1000000.0))
        with patch.object(swing_orders, '_now', return_value=at(self.day, '18:00')):
            self.assertEqual(r.confirm_swing_order(self.a.id, user=self.u, db=self.db)['order']['status'], 'queued')
        resp = r.skip_swing_order(self.a.id, user=self.u, db=self.db)
        self.assertEqual(resp.status_code, 409)                                   # already confirmed
        resp = r.confirm_swing_order(self.b.id, user=self.u, db=self.db)          # real clock: long past its deadline
        self.assertEqual(resp.status_code, 409)


class LiveTest(Base_):
    def setUp(self):
        Base_.setUp(self)                         # explicit: FourthReviewTest reuses this setUp
        self.u = self.user('live', 'auto', capital=200000)
        self.out = 'NSE:S039-EQ'
        self.held(self.u, self.out, 7, mode='live')
        self.broker = {self.out: 7}                      # what FYERS shows held for delivery
        self.calls = []
        self.funds = 1e9
        self.ids = iter(range(1000, 2000))
        self.place_effect = {}

        def place(app_id, token, *, symbol, side, qty, order_tag=None):
            self.calls.append((side, symbol, qty, order_tag))
            eff = self.place_effect.get(symbol)
            if eff:
                raise eff
            return str(next(self.ids))
        from server import broker_orders as bo
        for p in (patch('server.order_engine._live_creds', return_value=('APP', 'TOK')),
                  patch.object(bo, 'place_delivery_order', side_effect=place),
                  patch.object(bo, 'fetch_delivery_holdings', side_effect=lambda *a, **k: dict(self.broker)),
                  patch.object(bo, 'fetch_funds', side_effect=lambda *a, **k: self.funds),
                  patch.object(bo, 'invalidate_funds', return_value=None),
                  patch.object(bo, 'fetch_orderbook', return_value={}),          # no real broker call, ever
                  patch.object(bo, 'fetch_order_history', return_value={})):
            p.start(); self.addCleanup(p.stop)
        self.gen()

    def place(self, hhmm='09:25'):
        return swing_orders.place_queued_live(self.db, at(self.fill, hhmm))

    def fill_all(self, status='filled'):
        """The broker fills (or rejects) every placed order."""
        from server import broker_orders as bo
        book = {}
        for o in self.db.query(SwingOrder).filter_by(user_id=self.u.id, status='placed').all():
            if o.broker_order_id:
                book[o.broker_order_id] = {'status': status, 'traded_price': o.ref_price, 'tag': f'sw{o.id}',
                                           'filled_qty': o.qty if status == 'filled' else 0}
        with patch.object(bo, 'fetch_orderbook', return_value=book):
            swing_orders.sync_live(self.db, at(self.fill, '10:00'))

    def test_sells_first_buys_after_the_sells_fill_and_broker_ids_recorded(self):
        self.assertEqual(self.place(), 1)
        self.assertEqual(self.calls, [('SELL', self.out, 7, f'sw{self.orders(self.u, side="SELL")[0].id}')])
        self.assertIn('Held back: the sell of S039 has not filled yet', self.orders(self.u, side='BUY')[0].error)
        self.fill_all()
        n = self.place('09:28')
        self.assertTrue(all(c[0] == 'BUY' for c in self.calls[1:]))
        self.assertEqual(n, len(self.calls) - 1)
        for o in self.orders(self.u, side='BUY'):
            self.assertEqual(o.status, 'placed')
            self.assertTrue(o.broker_order_id)
            self.assertIn((o.side, o.symbol, o.qty, f'sw{o.id}'), self.calls)

    def test_a_rejected_sell_holds_the_buys_back(self):
        self.place(); self.fill_all('rejected')                   # e.g. no DDPI/eDIS at FYERS
        self.assertEqual(self.orders(self.u, side='SELL')[0].status, 'rejected')
        self.assertEqual(self.place('09:28'), 0)
        self.assertEqual(len(self.calls), 1)
        swing_orders.expire_due(self.db, at(self.fill, '15:00'))
        self.assertEqual({o.status for o in self.orders(self.u, side='BUY')}, {'expired'})

    def test_buys_capped_by_funds_and_by_swing_capital(self):
        self.place(); self.fill_all()
        buys = self.orders(self.u, side='BUY')
        need = [o.qty * o.ref_price * swing_orders.FUNDS_BUFFER for o in buys]
        self.funds = sum(need[:3]) + 1
        self.place('09:28')
        st = [o.status for o in self.orders(self.u, side='BUY')]
        self.assertEqual(st[:3], ['placed'] * 3)
        self.assertEqual(set(st[3:]), {'queued'})
        self.assertIn('Waiting for funds', self.orders(self.u, side='BUY')[3].error)
        # plenty of cash, but swing may not hold more than its share of the account: a smaller account today
        self.funds = 1e9
        self.account(self.u, self.fill, sum(o.qty * o.ref_price for o in buys[:5]) + 1)
        self.place('09:31')
        st = [o.status for o in self.orders(self.u, side='BUY')]
        self.assertEqual(st.count('placed'), 5)
        swing_orders.expire_due(self.db, at(self.fill, '15:00'))
        # not placed by 15:00: carried to the next session, as the model carries its unfilled orders (audit 2026-12-19)
        self.assertEqual({(o.status, o.fill_day) for o in self.orders(self.u, side='BUY')[5:]},
                         {('queued', self.dd[self.D + 2])})

    def test_broker_holdings_cap_sells_and_stop_repeat_buys(self):
        target = swing_orders._target(self.pf)
        self.broker = {self.out: 4, target[0]: 3}                # 3 sold outside the app; target[0] already owned
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        self.assertEqual((sell.qty, self.calls[0][2]), (4, 4))
        self.fill_all()
        self.place('09:28')
        b0 = [o for o in self.orders(self.u, side='BUY') if o.symbol == target[0]][0]
        self.assertEqual(b0.status, 'cancelled')
        self.assertNotIn(target[0], [c[1] for c in self.calls])

    def test_generation_reads_the_broker_sell_capped_and_held_not_rebought(self):
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        target = swing_orders._target(self.pf)
        self.broker = {self.out: 2, target[1]: 10}
        self.gen()
        self.assertEqual([(o.symbol, o.qty) for o in self.orders(self.u, side='SELL')], [(self.out, 2)])
        self.assertNotIn(target[1], [o.symbol for o in self.orders(self.u, side='BUY')])

    def test_nothing_is_placed_before_the_fill_day_or_when_switched_off(self):
        self.assertEqual(swing_orders.place_queued_live(self.db, at(self.day, '16:30')), 0)
        self.u.settings.data = {'swing_exec_mode': 'manual'}; self.db.commit()
        self.assertEqual(self.place(), 0)
        self.assertEqual(self.calls, [])
        self.assertEqual({o.status for o in self.orders(self.u)}, {'cancelled'})

    def test_no_saved_share_means_no_orders(self):
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        self.u.settings.data = {'swing_exec_mode': 'auto'}; self.db.commit()   # share never saved = 0 %
        self.assertEqual(self.gen(), 0)
        view = swing_orders.user_view(self.db, self.u)
        self.assertEqual((view['share_pct'], view['share_saved']), (0.0, False))
        self.assertTrue(any('0 %' in b for b in view['live_blockers']))

    def test_fills_and_rejections_are_synced_from_the_order_book(self):
        from server import broker_orders as bo
        self.place_effect = {self.out: bo.BrokerUncertain('no reply')}           # the sell's reply is lost
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        self.assertEqual((sell.status, sell.broker_order_id), ('placed', None))
        book = {'X9': {'status': 'filled', 'traded_price': 155.5, 'tag': f'sw{sell.id}', 'qty': 7, 'filled_qty': 7}}
        with patch.object(bo, 'fetch_orderbook', return_value=book):
            swing_orders.sync_live(self.db, at(self.fill, '10:00'))
        self.db.refresh(sell)
        self.assertEqual((sell.status, sell.broker_order_id, sell.fill_price), ('filled', 'X9', 155.5))
        self.place('09:28')
        b1, b2 = self.orders(self.u, side='BUY')[:2]
        book = {b1.broker_order_id: {'status': 'filled', 'traded_price': 101.25, 'tag': f'sw{b1.id}', 'filled_qty': b1.qty},
                b2.broker_order_id: {'status': 'rejected', 'traded_price': None, 'tag': f'sw{b2.id}', 'filled_qty': 0}}
        with patch.object(bo, 'fetch_orderbook', return_value=book):
            swing_orders.sync_live(self.db, at(self.fill, '10:00'))
        self.db.refresh(b1); self.db.refresh(b2)
        self.assertEqual((b1.status, b1.fill_price), ('filled', 101.25))
        self.assertEqual(b2.status, 'rejected')
        h = swing_orders.holdings(self.db, self.u.id, 'live')
        self.assertNotIn(self.out, h)
        self.assertEqual(h[b1.symbol]['qty'], b1.qty)

    def _lost_buy(self, holding_outside_app=0):
        """A buy whose send got no reply and never showed in the day's order book -> unconfirmed."""
        from server import broker_orders as bo
        self.place(); self.fill_all()
        b1 = self.orders(self.u, side='BUY')[0]
        self.place_effect = {b1.symbol: bo.BrokerUncertain('no reply')}
        self.place('09:28')
        self.db.refresh(b1)
        b1.sent_at = datetime.utcnow() - timedelta(seconds=swing_orders.UNCONFIRMED_GRACE_SECONDS + 5)
        self.db.commit()
        with patch.object(bo, 'fetch_orderbook', return_value={}):
            swing_orders.sync_live(self.db, at(self.fill, '10:00'))
        self.db.refresh(b1)
        self.assertEqual(b1.status, 'unconfirmed')                                 # not "rejected"
        return b1

    def test_holdings_never_settle_an_unconfirmed_order(self):
        b1 = self._lost_buy()
        self.broker[b1.symbol] = 200 + b1.qty                                      # the user owns 200 outside the app
        with patch('radar.utils.is_market_day', return_value=True):
            swing_orders.run_execution(self.db, now=at(self.dd[self.D + 2], '09:25'))
        self.db.refresh(b1)
        self.assertEqual(b1.status, 'unconfirmed')                                 # no fill inferred from holdings
        self.assertNotIn(b1.symbol, swing_orders.holdings(self.db, self.u.id, 'live'))

    def test_found_by_tag_later_the_same_day(self):
        from server import broker_orders as bo
        b1 = self._lost_buy()
        book = {'B77': {'status': 'filled', 'traded_price': 99.0, 'tag': f'sw{b1.id}', 'filled_qty': b1.qty}}
        with patch.object(bo, 'fetch_orderbook', return_value=book):
            swing_orders.sync_live(self.db, at(self.fill, '11:00'))
        self.db.refresh(b1)
        self.assertEqual((b1.status, b1.broker_order_id, b1.fill_price), ('filled', 'B77', 99.0))

    def test_settled_from_order_history_by_broker_id_on_a_later_day(self):
        from server import broker_orders as bo
        self.place(); self.fill_all()
        self.place('09:28')                                                       # buys placed, never synced
        b1 = self.orders(self.u, side='BUY')[0]
        swing_orders.expire_due(self.db, at(self.dd[self.D + 2], '09:20'))
        self.db.refresh(b1)
        self.assertEqual(b1.status, 'unconfirmed')
        hist = {b1.broker_order_id: {'status': 'filled', 'traded_qty': b1.qty - 1, 'traded_price': 98.5}}
        with patch.object(bo, 'fetch_order_history', return_value=hist) as fh, \
             patch('radar.utils.is_market_day', return_value=True):
            swing_orders.run_execution(self.db, now=at(self.dd[self.D + 2], '09:25'))
        self.db.refresh(b1)
        self.assertEqual((b1.status, b1.filled_qty, b1.fill_price), ('filled', b1.qty - 1, 98.5))
        self.assertEqual(fh.call_args.kwargs['from_date'], self.fill)

    def _history_case(self, row):
        """An order placed, never synced, unconfirmed the next day; FYERS order history answers with `row`
        (parsed by the REAL fetch_order_history, not the test stub)."""
        from server import broker_orders as bo
        self.place(); self.fill_all(); self.place('09:28')
        b1 = self.orders(self.u, side='BUY')[0]
        for o in self.orders(self.u, side='BUY')[1:]:                              # only b1 is left unknown
            o.status = 'filled'
        self.db.commit()
        swing_orders.expire_due(self.db, at(self.dd[self.D + 2], '09:20'))

        class Fy:
            def orderhistory(self, data):
                return {'s': 'ok', 'data': [{'id_fyers': b1.broker_order_id, **row}]}
        with patch.object(bo, '_model', return_value=Fy()), \
             patch.object(bo, 'fetch_order_history', side_effect=REAL_HISTORY):
            import uuid                                                            # own app id: no shared rate pacer
            swing_orders.reconcile_unconfirmed(self.db, self.u, f'APPH-{uuid.uuid4().hex[:8]}', 'TOK',
                                               at(self.dd[self.D + 2], '09:25'))
        self.db.refresh(b1)
        return b1

    def test_history_numeric_status_code_settles_a_fill(self):
        b = self._history_case({'status': 2, 'filled_qty': 3, 'traded_price': 99.0})
        self.assertEqual((b.status, b.filled_qty, b.fill_price), ('filled', 3, 99.0))   # order-book code 2 = filled

    def test_history_unknown_status_or_missing_traded_qty_stays_unconfirmed(self):
        for row in ({'status': 'Pending Review', 'tradedQty': 0}, {'status': 'Executed', 'traded_price': 99.0},
                    {'status': 'Cancelled'}, {'status': 6, 'filledQty': 0}, {'status': None}, {'status': True}):
            with self.subTest(row=row):
                self.setUp()
                self.assertEqual(self._history_case(row).status, 'unconfirmed')

    def test_history_rejection_and_cancel_settle(self):
        self.assertEqual(self._history_case({'status': 'Rejected'}).status, 'rejected')
        self.setUp()
        self.assertEqual(self._history_case({'status': 7, 'tradedQty': 0}).status, 'cancelled')

    def test_the_fill_day_lost_reply_alerts_once(self):
        from server import broker_orders as bo
        with patch('server.notifications.notify_trade_alert') as alert:
            b1 = self._lost_buy()
            name = b1.symbol.replace('NSE:', '').replace('-EQ', '')
            self.assertEqual(len([c for c in alert.call_args_list if f' {name}:' in c.args[2]]), 1)   # fill-day path alerts
            book = {'B5': {'status': 'pending', 'traded_price': None, 'tag': f'sw{b1.id}', 'filled_qty': 0}}
            with patch.object(bo, 'fetch_orderbook', return_value=book):        # found again: back to placed...
                swing_orders.sync_live(self.db, at(self.fill, '11:00'))
            self.db.refresh(b1); self.assertEqual(b1.status, 'placed')
            swing_orders.expire_due(self.db, at(self.dd[self.D + 2], '09:20'))  # ...unconfirmed again next day
        self.db.refresh(b1); self.assertEqual(b1.status, 'unconfirmed')
        mine = [c for c in alert.call_args_list if f' {name}:' in c.args[2]]      # other orders alert for themselves
        self.assertEqual(len(mine), 1)                                             # sync path alerted; no second alert

    def test_resolve_rejects_non_finite_prices_and_string_booleans(self):
        from server.routers import swing as r
        b1 = self._lost_buy()
        for qty, price in ((1, 'nan'), (1, 'inf'), (1, float('nan')), ('inf', 100), (1.5, 100), (True, 100)):
            with self.subTest(qty=qty, price=price), self.assertRaises(swing_orders.SwingError):
                swing_orders.resolve(self.db, self.u, b1.id, filled=True, qty=qty, price=price)

        class Req:
            def __init__(self, body): self.body = body
            async def json(self): return self.body
        import asyncio
        resp = asyncio.run(r.resolve_swing_order(b1.id, Req({'filled': 'false'}), user=self.u, db=self.db))
        self.assertEqual(resp.status_code, 400)
        self.db.refresh(b1); self.assertEqual(b1.status, 'unconfirmed')                # "false" did NOT mark it filled
        out = asyncio.run(r.resolve_swing_order(b1.id, Req({'filled': False}), user=self.u, db=self.db))
        self.assertEqual(out['order']['status'], 'cancelled')

    def test_an_unconfirmed_symbol_gets_no_new_orders(self):
        self.db.add(SwingOrder(user_id=self.u.id, day='2025-11-01', fill_day='2025-11-03', symbol=self.out,
                               side='SELL', qty=7, status='unconfirmed', mode='live'))
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        self.gen()
        self.assertEqual(self.orders(self.u, side='SELL'), [])                     # not sold a second time

    def test_the_user_settles_an_unconfirmed_order(self):
        from server.routers import swing as r
        b1 = self._lost_buy()
        other = self.user('live', 'auto')
        with self.assertRaises(swing_orders.SwingError):
            swing_orders.resolve(self.db, other, b1.id, filled=False)
        for bad in ((0, 100), (b1.qty + 1, 100), (1, 0), ('x', 1)):
            with self.assertRaises(swing_orders.SwingError):
                swing_orders.resolve(self.db, self.u, b1.id, filled=True, qty=bad[0], price=bad[1])
        o = swing_orders.resolve(self.db, self.u, b1.id, filled=True, qty=b1.qty, price=101.5)
        self.assertEqual((o.status, o.filled_qty, o.fill_price), ('filled', b1.qty, 101.5))
        self.assertEqual(swing_orders.holdings(self.db, self.u.id, 'live')[b1.symbol]['qty'], b1.qty)
        with self.assertRaises(swing_orders.SwingError):                           # only once
            swing_orders.resolve(self.db, self.u, b1.id, filled=False)
        self.assertEqual(swing_orders.user_view(self.db, self.u)['unconfirmed'], 0)

    def test_the_unconfirmed_alert_goes_out_once(self):
        self.place()
        with patch('server.notifications.notify_trade_alert') as alert:
            swing_orders.expire_due(self.db, at(self.dd[self.D + 2], '09:20'))
            swing_orders.expire_due(self.db, at(self.dd[self.D + 2], '09:23'))
        alert.assert_called_once()

    def test_a_part_fill_still_pending_at_the_close_is_booked(self):
        from server import broker_orders as bo
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        book = {sell.broker_order_id: {'status': 'pending', 'traded_price': 150.0, 'tag': f'sw{sell.id}', 'filled_qty': 3}}
        with patch.object(bo, 'fetch_orderbook', return_value=book):
            swing_orders.sync_live(self.db, at(self.fill, '14:00'))
            self.db.refresh(sell)
            self.assertEqual(sell.status, 'placed')                                # still working mid-day
            swing_orders.sync_live(self.db, at(self.fill, '15:33'))
        self.db.refresh(sell)
        self.assertEqual((sell.status, sell.filled_qty, sell.fill_price), ('filled', 3, 150.0))
        self.assertEqual(swing_orders.holdings(self.db, self.u.id, 'live')[self.out]['qty'], 4)

    def test_a_rejected_send_is_recorded_and_a_busy_broker_is_retried(self):
        from server import broker_orders as bo
        self.place(); self.fill_all()
        b1, b2 = self.orders(self.u, side='BUY')[:2]
        self.place_effect = {b1.symbol: bo.OrderError('RMS: no funds'), b2.symbol: bo.BrokerUnavailable('circuit open')}
        self.place('09:28')
        self.db.refresh(b1); self.db.refresh(b2)
        self.assertEqual(b1.status, 'rejected'); self.assertIn('RMS', b1.error)
        self.assertEqual((b2.status, b2.sent_at), ('queued', None))

    def test_run_execution_takes_the_lease_and_is_idle_without_open_orders(self):
        with patch('radar.utils.is_market_day', return_value=True):
            out = swing_orders.run_execution(self.db, now=at(self.fill, '09:25'))
        self.assertEqual(out['sent'], 1)                                           # the sell; buys wait for it
        from server.models import EngineLease
        self.assertIsNone(self.db.query(EngineLease).filter_by(name='swing-exec').first())   # released
        with patch('server.order_engine._hold_lease', return_value=False), \
             patch('radar.utils.is_market_day', return_value=True):
            self.assertEqual(swing_orders.run_execution(self.db, now=at(self.fill, '09:30')), {'busy': True})
        self.db.query(SwingOrder).delete(); self.db.commit()
        self.assertEqual(swing_orders.run_execution(self.db, now=at(self.fill, '09:30')), {'idle': True})

    def test_a_sent_order_never_confirmed_becomes_unconfirmed_next_day(self):
        self.place()
        swing_orders.expire_due(self.db, at(self.dd[self.D + 2], '09:20'))
        self.assertEqual(self.orders(self.u, side='SELL')[0].status, 'unconfirmed')


class FourthReviewTest(Base_):
    """Fresh-review fixes: per-user isolation, exposure caps, phantom holdings, user-only mode, lookup cap.
    Uses LiveTest's setup and helpers (not its tests)."""
    setUp, place, fill_all = LiveTest.setUp, LiveTest.place, LiveTest.fill_all

    def test_one_users_error_does_not_stop_the_others(self):
        import io
        from contextlib import redirect_stdout
        v = self.user('live', 'auto', capital=200000)
        self.held(v, self.out, 7, mode='live')
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        self.gen()
        real = swing_orders.reconcile_unconfirmed

        def boom(db, user, *a, **k):
            if user.id == self.u.id:
                raise RuntimeError('token=SECRET-TOKEN-123')
            return real(db, user, *a, **k)
        buf = io.StringIO()
        with patch.object(swing_orders, 'reconcile_unconfirmed', side_effect=boom), redirect_stdout(buf):
            sent = self.place()
        self.assertEqual(sent, 1)                                                   # v's sell went out
        self.assertEqual(self.orders(v, side='SELL')[0].status, 'placed')
        self.assertIn('RuntimeError', buf.getvalue())
        self.assertNotIn('SECRET', buf.getvalue())                                  # type only, never the text

    def test_one_bad_order_does_not_stop_the_sync_of_the_others(self):
        from server import broker_orders as bo
        self.place(); self.fill_all(); self.place('09:28')
        b1, b2 = self.orders(self.u, side='BUY')[:2]
        book = {o.broker_order_id: {'status': 'filled', 'traded_price': 100.0, 'tag': f'sw{o.id}', 'filled_qty': o.qty}
                for o in (b1, b2)}
        real = swing_orders._apply_broker_status
        calls = {'n': 0}

        def flaky(*a, **k):
            calls['n'] += 1
            if calls['n'] == 1:
                raise ValueError('odd row')
            return real(*a, **k)
        with patch.object(bo, 'fetch_orderbook', return_value=book), \
             patch.object(swing_orders, '_apply_broker_status', side_effect=flaky):
            swing_orders.sync_live(self.db, at(self.fill, '10:00'))
        self.db.refresh(b1); self.db.refresh(b2)
        self.assertEqual(sorted([b1.status, b2.status]), ['filled', 'placed'])

    def test_a_skipped_sell_holds_back_the_rebalances_buys(self):
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        self.u.settings.data = {'swing_exec_mode': 'semi', 'swing_share_pct': 100}; self.db.commit()
        self.gen()
        swing_orders.skip(self.db, self.u, self.orders(self.u, side='SELL')[0].id)
        for o in self.orders(self.u, side='BUY'):
            swing_orders.confirm(self.db, self.u, o.id, now=at(self.day, '18:00'))
        self.assertEqual(self.place(), 0)
        self.assertEqual(self.calls, [])
        self.assertIn('was skipped', self.orders(self.u, side='BUY')[0].error)
        view = swing_orders.user_view(self.db, self.u)
        self.assertTrue(any('was skipped' in (o['error'] or '') for o in view['orders']))   # shown on the Swing page

    def test_buys_capped_by_the_target_minus_what_swing_already_holds(self):
        self.place(); self.fill_all()                                               # the S039 sell is done
        big = 'NSE:S001-EQ'
        close = [r for r in self.bars[big] if r[0] == self.day][0][4]
        n = int(150000 // close)
        self.held(self.u, big, n, mode='live', price=close / 2)                     # ~₹1.5L of stock at today's value
        self.broker[big] = n
        self.place('09:28')
        buys = [o for o in self.orders(self.u, side='BUY') if o.symbol != big]
        placed = sum(o.qty * o.ref_price for o in buys if o.status == 'placed')
        self.assertLessEqual(placed, 200000 - n * close + 0.01)                     # target 2L minus market value held
        self.assertTrue(any('room left in the swing target' in (o.error or '') for o in buys if o.status == 'queued'))

    def test_shares_sold_outside_the_app_are_not_counted_and_are_shown(self):
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        t0 = swing_orders._target(self.pf)[0]
        self.held(self.u, t0, 9, mode='live')                                      # the app thinks 9 are held...
        self.broker = {self.out: 7}                                                # ...FYERS shows none
        self.gen()
        self.assertIn(t0, [o.symbol for o in self.orders(self.u, side='BUY')])     # in the list and not really held: bought
        view = swing_orders.user_view(self.db, self.u)
        self.assertEqual(view['sold_outside'], [{'symbol': t0, 'app_qty': 9, 'broker_qty': 0}])
        self.assertNotIn(t0, [h['symbol'] for h in view['holdings']])
        self.assertEqual(swing_orders.holdings(self.db, self.u.id, 'live')[t0]['qty'], 9)   # history untouched

    def test_lookups_stop_after_two_trading_days_with_one_reminder(self):
        from server import broker_orders as bo
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        sell.status = 'unconfirmed'; self.db.commit()
        late = at(self.dd[self.D + 4], '10:00')                                    # 3 trading days after the fill day
        with patch.object(bo, 'fetch_order_history', return_value={}) as fh, \
             patch('server.notifications.notify_trade_alert') as alert:
            swing_orders._reconcile_all(self.db, at(self.dd[self.D + 3], '10:00'))  # 2nd trading day: still looked up
            self.assertEqual(fh.call_count, 1)
            swing_orders._reconcile_all(self.db, late)
            swing_orders._reconcile_all(self.db, late)
        self.assertEqual(fh.call_count, 1)                                         # no more lookups
        self.assertEqual(alert.call_count, 1)                                      # one reminder
        self.db.refresh(sell); self.assertEqual(sell.status, 'unconfirmed')

    def test_swing_reads_are_not_protective(self):
        from server import broker_orders as bo
        from unittest.mock import Mock

        class Fy:
            def holdings(self): return {'s': 'ok', 'holdings': []}
            def positions(self): return {'s': 'ok', 'netPositions': []}
        tripped = Mock(); tripped.before.side_effect = bo.BrokerUnavailable('circuit open')
        with patch.object(bo, '_model', return_value=Fy()), patch.object(bo, '_breaker', return_value=tripped), \
             patch.object(bo, 'fetch_delivery_holdings', side_effect=REAL_DELIVERY):
            with self.assertRaises(bo.BrokerUnavailable):
                bo.fetch_delivery_holdings('APPNP-1', 't')
        with patch.object(bo, 'fetch_orderbook', return_value={}) as ob:
            self.place()
            swing_orders.sync_live(self.db, at(self.fill, '10:00'))
        self.assertEqual(ob.call_args.kwargs.get('protective'), False)


class AccountShareTest(Base_):
    """ONE account, ONE capital: swing's target is a share of the account total (server/capital.py)."""
    setUp, place, fill_all = LiveTest.setUp, LiveTest.place, LiveTest.fill_all

    def test_after_gains_the_rebalance_buys_back_to_target_within_funds(self):
        # 20 holdings bought with ₹25,000 slots (₹10L account, 50 % share), all up 20 %: swing ₹6L, cash ₹5L.
        self.db.query(SwingOrder).delete(); self.db.commit()
        u = self.u = self.user('live', 'auto', capital=1000000, share=50)
        target = swing_orders._target(self.pf)
        out = [s_ for s_ in self.bars if s_ not in target and s_ != swing.BENCH][:5]
        self.broker, value = {}, 0.0
        for sym in target[:15] + out:
            close = [r for r in self.bars[sym] if r[0] == self.day][0][4]           # the last stored close
            qty = int(25000 // (close / 1.2))
            self.held(u, sym, qty, mode='live', price=close / 1.2)
            self.broker[sym] = qty
            value += qty * close
        for d in self.dd[self.D:self.D + 6]:
            self.account(u, d, 500000 + value, swing_value=value, share=50)       # total = cash + swing value
        self.funds = 4.89e6
        self.gen()
        self.assertEqual((len(self.orders(u, side='SELL')), len(self.orders(u, side='BUY'))), (5, 5))
        self.place(); self.fill_all()                                             # the 5 sells fill
        self.place('09:28')
        buys = self.orders(u, side='BUY')
        tgt = (500000 + value) * 0.5
        held = swing_orders._committed(self.db, u.id, self.broker)
        self.assertLessEqual(held, tgt + 0.01)                                     # never past the share
        left = [o.qty * o.ref_price for o in buys if o.status == 'queued']
        self.assertTrue(all(c > tgt - held for c in left))                         # bought as far back to target as fits
        self.assertGreaterEqual(sum(o.status == 'placed' for o in buys), 3)

    def test_a_zero_share_means_no_orders_paper_or_live(self):
        self.db.query(SwingOrder).delete(); self.db.commit()
        live = self.user('live', 'auto', share=0)
        paper = self.user('paper', 'semi', share=0)
        self.gen()
        self.assertEqual((self.orders(live), self.orders(paper)), ([], []))
        self.assertTrue(any('0 %' in b for b in swing_orders.user_view(self.db, paper)['live_blockers']))

    def test_the_swing_target_follows_the_account_total(self):
        self.db.query(SwingOrder).delete(); self.db.commit()
        small = self.user('live', 'auto', capital=400000, share=50)
        big = self.user('live', 'auto', capital=800000, share=50)
        self.gen()
        a = {o.symbol: o.qty for o in self.orders(small, side='BUY')}
        b = {o.symbol: o.qty for o in self.orders(big, side='BUY')}
        sym = next(iter(a))
        px = self.orders(small, side='BUY')[0].ref_price
        self.assertEqual(a[sym], math.floor(400000 * 0.5 / swing.SLOTS / px))     # 50 % of ₹4L / 20
        self.assertGreater(b[sym], a[sym] * 1.9)                                   # twice the account: ~twice the slot

    def test_live_waits_for_the_morning_account_figure(self):
        from server.models import AccountDay
        self.db.query(SwingOrder).delete()
        self.u.settings.data = {'swing_exec_mode': 'manual'}; self.db.commit()   # only the new user trades here
        u = self.user('live', 'auto', capital=1000000)
        self.db.query(AccountDay).filter_by(user_id=u.id).delete(); self.db.commit()
        self.gen()
        self.assertEqual(self.orders(u), [])                                       # no figure for the decision day
        for d in (self.day,):
            self.account(u, d, 1000000)
        self.gen()
        self.assertEqual(len(self.orders(u)), 20)
        self.assertIsNone(swing_orders.account_figure(self.db, u, now=at(self.fill, '09:25'))[0])
        self.assertEqual(self.place(), 0)                                          # fill day: no morning figure yet
        o = self.orders(u)[0]
        self.assertEqual(o.status, 'queued')
        self.assertIn('account figure', o.error)
        self.assertEqual(self.calls, [])
        self.account(u, self.fill, 1000000)                                        # taken at the morning's first pass
        self.assertGreater(self.place('09:28'), 0)


class AccountSplitTest(Base_):
    """The live day's split is the morning figure's: swing never takes more than that morning reserved for it."""
    setUp, place, fill_all = LiveTest.setUp, LiveTest.place, LiveTest.fill_all

    def _fresh(self, **kw):
        self.db.query(SwingOrder).delete()
        self.u.settings.data = {'swing_exec_mode': 'manual'}; self.db.commit()   # only the new user trades here
        return self.user('live', 'auto', **kw)

    def test_a_share_change_mid_day_applies_from_the_next_morning(self):
        u = self._fresh(capital=1000000, share=10)                                # the morning figure: 10 % of ₹10L
        u.settings.data = {'swing_exec_mode': 'auto', 'swing_share_pct': 60, 'capital_inr': 1000000}
        self.db.commit()                                                          # raised to 60 % after the morning
        self.gen()
        b = self.orders(u, side='BUY')
        self.assertEqual(b[0].qty, math.floor(1000000 * 0.10 / swing.SLOTS / b[0].ref_price))   # sized on 10 %
        self.place()
        placed = sum(o.qty * o.ref_price for o in self.orders(u, side='BUY') if o.status == 'placed')
        self.assertLessEqual(placed, 100000 + 0.01)                                # never the 60 % (₹6L)
        with patch.object(swing_orders, '_now', return_value=at(self.fill, '10:00')):
            view = swing_orders.user_view(self.db, u)
        self.assertEqual((view['share_pct'], view['account']['share_pct']), (60.0, 10))

    def test_swing_spends_only_its_reserve_plus_todays_sale_proceeds(self):
        self.account(self.u, self.fill, 200000, reserved=30000)                   # this morning reserved ₹30,000
        self.place(); self.fill_all()                                             # the S039 sell fills
        sell = self.orders(self.u, side='SELL')[0]
        self.place('09:28')
        buys = self.orders(self.u, side='BUY')
        placed = sum(o.qty * o.ref_price for o in buys if o.status == 'placed')
        cap = 30000 + 0.8 * sell.fill_price * sell.filled_qty                    # 80 % of today's sale counted
        self.assertLessEqual(placed, cap + 0.01)                                   # FYERS funds are plentiful (₹1e9)
        self.assertGreater(placed, 0)
        self.assertTrue(any('swing cash left today' in (o.error or '') for o in buys if o.status == 'queued'))
        with patch.object(swing_orders, '_now', return_value=at(self.fill, '10:00')):
            left = swing_orders.user_view(self.db, self.u)['account']['swing_cash_left']
        self.assertAlmostEqual(left, round(cap - placed, 2), places=1)

    def test_a_rebalance_uses_a_figure_up_to_five_trading_days_old(self):
        from server.models import AccountDay
        u = self._fresh(capital=1000000)
        self.db.query(AccountDay).filter_by(user_id=u.id).delete(); self.db.commit()
        old = swing_orders.trading_days_back(self.day, 2)                          # no login on D or the day before
        self.account(u, old, 600000)
        self.gen()
        b = self.orders(u, side='BUY')
        self.assertEqual(len(b), 20)
        self.assertEqual(b[0].qty, math.floor(600000 / swing.SLOTS / b[0].ref_price))

    def test_no_recent_figure_is_a_visible_blocker(self):
        from server.models import AccountDay
        u = self._fresh(capital=1000000)
        self.db.query(AccountDay).filter_by(user_id=u.id).delete(); self.db.commit()
        stale = swing_orders.trading_days_back(self.day, 7)
        self.account(u, stale, 600000)
        self.gen()
        self.assertEqual(self.orders(u), [])
        msgs = swing_orders.user_view(self.db, u)['live_blockers']
        self.assertTrue(any(f'Rebalance of {self.day} not prepared: no account figure since {stale}' in m for m in msgs), msgs)


class SwingStartTest(Base_):
    """Follow-ups: swing switched on after the morning figure; same-day sale proceeds counted at 80 %."""
    setUp, place, fill_all = LiveTest.setUp, LiveTest.place, LiveTest.fill_all

    def _fresh(self, **kw):
        self.db.query(SwingOrder).delete()
        self.u.settings.data = {'swing_exec_mode': 'manual'}; self.db.commit()
        self.u = self.user('live', 'auto', **kw)                                 # fill_all() fills self.u's orders
        return self.u

    def test_swing_turned_on_after_the_decision_days_figure_says_exactly_what_happens(self):
        u = self._fresh(capital=1000000)
        for d in self.dd[self.D:self.D + 6]:
            self.account(u, d, 1000000, share=0)                                  # figures taken with swing off
        self.gen()
        self.assertEqual(self.orders(u), [])                                       # nothing bought from a ₹0 target
        swing._put(self.db, 'portfolio', self.pf)
        with patch.object(swing_orders, '_now', return_value=at(self.day, '18:00')):
            msgs = swing_orders.user_view(self.db, u)['live_blockers']
        nxt = self.day
        for _ in range(swing.REBALANCE_EVERY):
            nxt = swing_orders.next_trading_day(nxt)
        want = (f'The rebalance decided on {self.day} was sized from that figure, so it buys nothing for you; your '
                f'first buys come at the next rebalance, expected to be decided on {nxt}')
        self.assertTrue(any('Swing starts with tomorrow morning' in m and want in m for m in msgs), msgs)

    def test_without_a_pending_rebalance_the_next_decision_date_is_shown(self):
        u = self._fresh(capital=1000000)
        for d in self.dd[self.D:self.D + 6]:
            self.account(u, d, 1000000, share=0)
        swing._put(self.db, 'portfolio', {'pending': None, 'since_rebalance': 15, 'curve': [[self.day, 1, 1]]})
        with patch.object(swing_orders, '_now', return_value=at(self.day, '18:00')):
            msgs = swing_orders.user_view(self.db, u)['live_blockers']
        self.assertTrue(any(f'expected to be decided on {self.dd[self.D + 6]}' in m for m in msgs), msgs)

    def test_only_80_percent_of_todays_sale_proceeds_are_spent(self):
        u = self._fresh(capital=200000)
        self.held(u, self.out, 120, mode='live', price=100.0)
        self.broker = {self.out: 120}
        for d in self.dd[self.D:self.D + 6]:
            self.account(u, d, 200000, reserved=0)                                # no reserve: only the sale's cash
        self.gen()
        self.place(); self.fill_all()
        sell = self.orders(u, side='SELL')[0]
        proceeds = sell.fill_price * sell.filled_qty
        self.place('09:28')
        buys = self.orders(u, side='BUY')
        placed = sum(o.qty * o.ref_price for o in buys if o.status == 'placed')
        self.assertLessEqual(placed, 0.8 * proceeds + 0.01)
        slot = max(o.qty * o.ref_price for o in buys)
        self.assertGreater(placed, 0.8 * proceeds - slot)                          # as many as fit
        self.assertTrue(any('80% of today' in (o.error or '') for o in buys if o.status == 'queued'))


class UserOnlyModeTest(Base_):
    def test_config_can_never_switch_swing_on(self):
        from radar.control import ControlError, USER_EDITABLE, validate_config_patch
        for k, v in (('swing_exec_mode', 'auto'), ('swing_share_pct', 5)):
            with self.assertRaises(ControlError):
                validate_config_patch({k: v})                                     # the global (admin) writer
            self.assertEqual(validate_config_patch({k: v}, allowed_keys=USER_EDITABLE), {k: v})
        u = self.user('paper', None)                                               # never chose
        self.assertEqual(swing_orders.swing_settings(u, {'swing_exec_mode': 'auto'})['mode'], 'manual')
        self.assertEqual(swing_orders.generate_orders(self.db, self.pf, now=at(self.day, '17:00'),
                                                      cfg={'swing_exec_mode': 'auto'}), 0)


class CalendarTest(unittest.TestCase):
    def test_special_sessions_and_holidays_are_not_fill_days(self):
        self.assertEqual(swing_orders.next_trading_day('2026-11-06'), '2026-11-09')   # not Sunday's Muhurat
        self.assertEqual(swing_orders.next_trading_day('2026-11-09'), '2026-11-11')   # 10th: a holiday
        self.assertEqual(swing_orders.next_trading_day('2026-12-24'), '2026-12-28')   # Christmas + weekend

    def test_a_year_without_a_holiday_calendar_is_refused_for_live(self):
        self.assertTrue(swing_orders.calendar_known('2026-06-01'))
        self.assertTrue(swing_orders.calendar_known('2027-01-26'))         # NSE's 2027 list is loaded
        self.assertFalse(swing_orders.calendar_known('2028-01-03'))


class CalendarLiveRefusalTest(Base_):
    def test_live_orders_refused_when_the_fill_day_has_no_calendar(self):
        u = self.user('live', 'auto')
        with patch.object(swing_orders, 'calendar_known', return_value=False), \
             patch('server.order_engine._live_creds', return_value=('A', 'T')):
            self.assertEqual(self.gen(), 0)
            p = self.user('paper', 'auto')                                        # paper is unaffected
            self.assertEqual(self.gen(), 20)
            self.assertEqual(len(self.orders(p)), 20)
            self.db.add(SwingOrder(user_id=u.id, day='2025-11-01', fill_day=self.fill, symbol='NSE:S001-EQ',
                                   side='BUY', qty=1, ref_price=100, status='queued', mode='live'))
            self.db.commit()
            from server import broker_orders as bo
            with patch.object(bo, 'place_delivery_order') as send:
                swing_orders.place_queued_live(self.db, at(self.fill, '09:25'))
            send.assert_not_called()
            o = self.db.query(SwingOrder).filter_by(user_id=u.id).first()
            self.assertIn('holiday calendar', o.error)


class ReviewFixesTest(Base_):
    def test_confirm_and_skip_are_atomic(self):
        u = self.user('paper', 'semi'); self.gen()
        a = self.orders(u)[0]
        other = sessionmaker(bind=self.db.get_bind(), future=True)()                  # another request skips it...
        other.query(SwingOrder).filter_by(id=a.id).update({'status': 'skipped'}); other.commit(); other.close()
        self.assertEqual(a.status, 'awaiting')                                       # ...this session's copy is stale
        with self.assertRaises(swing_orders.SwingError):
            swing_orders.confirm(self.db, u, a.id, now=at(self.day, '18:00'))
        self.db.refresh(a)
        self.assertEqual(a.status, 'skipped')

    def test_a_symbol_with_a_sell_in_flight_is_not_sold_again(self):
        u = self.user('paper', 'auto')
        out = 'NSE:S039-EQ'
        self.held(u, out, 7)
        self.db.add(SwingOrder(user_id=u.id, day='2025-11-01', fill_day='2025-11-03', symbol=out, side='SELL',
                               qty=7, status='queued', mode='paper'))
        self.db.commit()
        self.gen()
        self.assertEqual(self.orders(u, side='SELL'), [])

    def test_paper_fill_cancelled_when_the_user_switched_off_or_went_live(self):
        u, v = self.user('paper', 'auto'), self.user('paper', 'auto')
        self.gen()
        u.settings.data = {'swing_exec_mode': 'manual'}
        v.trading_mode = 'live'
        self.db.commit()
        self.store(self.D + 1)
        swing_orders.fill_paper(self.db)
        self.assertEqual({o.status for o in self.orders(u) + self.orders(v)}, {'cancelled'})

    def test_buy_cost_is_counted_once(self):
        u = self.user('paper', 'auto')
        sym = 'NSE:S001-EQ'
        for side, px, cost, when in (('BUY', 100.0, 2.5, 1), ('SELL', 110.0, 2.75, 2)):
            self.db.add(SwingOrder(user_id=u.id, day=f'2025-01-0{when}', fill_day=f'2025-01-0{when}', symbol=sym,
                                   side=side, qty=10, status='filled', mode='paper', fill_price=px, filled_qty=10,
                                   cost=cost, filled_at=datetime(2025, 1, when)))
            self.db.commit()
            if side == 'BUY':
                self.assertEqual(swing_orders.realized(self.db, u.id, 'paper'), 0.0)     # open: cost is in open P&L only
                self.assertEqual(swing_orders.holdings(self.db, u.id, 'paper')[sym]['cost'], 2.5)
        self.assertEqual(swing_orders.realized(self.db, u.id, 'paper'), round(100 - 2.5 - 2.75, 2))

    def test_funds_buffer_is_five_percent(self):
        self.assertGreaterEqual(swing_orders.FUNDS_BUFFER, 1.05)


class BrokerReadsTest(unittest.TestCase):
    def _fy(self, positions, holdings=None):
        class Fy:
            def positions(self):
                return {'s': 'ok', 'netPositions': positions}

            def holdings(self):
                return {'s': 'ok', 'holdings': holdings or []}
        return Fy()

    def test_intraday_readers_never_see_cnc_rows(self):
        from server import broker_orders as bo
        rows = [{'symbol': 'NSE:X-EQ', 'productType': 'INTRADAY', 'netQty': 10, 'realized_profit': 5.0, 'unrealized_profit': 1.0},
                {'symbol': 'NSE:X-EQ', 'productType': 'CNC', 'netQty': -10, 'realized_profit': 900.0, 'unrealized_profit': 0.0}]
        with patch.object(bo, '_model', return_value=self._fy(rows)), patch.object(bo, '_valkey_client', return_value=None):
            self.assertEqual(bo.fetch_positions('APPP-1', 't')['X']['net_qty'], 10)
            bo._PNL_CACHE.clear()
            snap = bo.broker_pnl_snapshot('APPP-1', 't', max_age=0)
        self.assertEqual((snap['realized'], snap['unrealized']), (5.0, 1.0))       # the swing sale's 900 is not in it

    def test_delivery_holdings_add_demat_and_todays_cnc(self):
        from server import broker_orders as bo
        rows = [{'symbol': 'NSE:X-EQ', 'productType': 'INTRADAY', 'netQty': 10},
                {'symbol': 'NSE:Y-EQ', 'productType': 'CNC', 'netQty': 4}]
        rows.append({'symbol': 'NSE:Z-EQ', 'productType': 'CNC', 'netQty': -20})     # sold 20 of 50 today
        hold = [{'symbol': 'NSE:Y-EQ', 'quantity': 6, 'remainingQuantity': 6, 'holdingType': 'HLD'},
                {'symbol': 'NSE:Z-EQ', 'quantity': 50, 'remainingQuantity': 30, 'holdingType': 'HLD'}]
        with patch.object(bo, '_model', return_value=self._fy(rows, hold)):
            self.assertEqual(bo.fetch_delivery_holdings('APPP-2', 't'), {'NSE:Y-EQ': 10, 'NSE:Z-EQ': 30})

    def test_order_history_parsing(self):
        from server import broker_orders as bo
        sent = []

        class Fy:
            def orderhistory(self, data):
                sent.append(data)
                return {'s': 'ok', 'data': [
                    {'id_fyers': '26020100012037', 'status': 'Executed', 'tradedqty': 7, 'traded_price': 15013},
                    {'id_fyers': '26020100012038', 'status': 'Rejected', 'tradedQty': 0, 'traded_price': 0},
                    {'id_fyers': '26020100012039', 'status': 'Cancelled', 'tradedQty': 2, 'traded_price': 10.5}]}
        with patch.object(bo, '_model', return_value=Fy()):
            out = bo.fetch_order_history('APPP-3', 't', symbol='NSE:SBIN-EQ', from_date='2026-02-01', to_date='2026-02-01')
        self.assertEqual(out['26020100012037'], {'status': 'filled', 'traded_qty': 7, 'traded_price': 15013.0})
        self.assertEqual(out['26020100012038']['status'], 'rejected')
        self.assertEqual((out['26020100012039']['status'], out['26020100012039']['traded_qty']), ('cancelled', 2))
        self.assertEqual((sent[0]['symbol'], sent[0]['from_date']), ('NSE:SBIN-EQ', '2026-02-01'))

class ModelResetTest(Base_):
    D = 260

    def setUp(self):
        super().setUp()
        self.big = 'NSE:S000-EQ'                                                  # strongest, priced above ₹10,000
        self.bars[self.big] = series(self.dd, 10000, 0.30, vol=1e6 * 200)
        self.store(self.D)

    def _recompute(self, i):
        uni = [s for s in self.bars if s != swing.BENCH]
        with patch.object(swing, 'universe_symbols', return_value=uni), \
             patch.object(swing, 'final_day_cutoff', return_value=self.dd[i]):
            return swing.recompute(self.db)

    def test_reset_starts_fresh_at_ten_lakh_and_buys_the_expensive_stock(self):
        close = [r for r in self.bars[self.big] if r[0] == self.day][0][4]
        self.assertGreater(close, 10000)
        old = swing.step_portfolio({'cash': 200000.0, 'start_capital': 200000.0}, self._cut(self.D), self.day)
        old = swing.step_portfolio(old, self._cut(self.D + 1), self.fill)
        self.assertNotIn(self.big, [h['symbol'] for h in old['holdings']])       # ₹10,000 slot: could not buy it
        swing._put(self.db, 'portfolio', old)
        out = swing.reset_model_portfolio(self.db)
        self.assertTrue(out['ok'] and out['backed_up'])
        self.assertIsNone(swing._get(self.db, 'portfolio'))
        self.assertEqual(swing._get(self.db, 'portfolio_backup')['portfolio'], old)
        self._recompute(self.D)
        pf = swing._get(self.db, 'portfolio')
        self.assertEqual([c[0] for c in pf['curve']], [self.day])                 # only the latest day stepped
        self.assertEqual((pf['start_capital'], pf['holdings'], pf['pending']['decided']), (1000000.0, [], self.day))
        self.assertIn(self.big, pf['pending']['buy'])
        self.store(self.D + 1)
        self._recompute(self.D + 1)
        pf = swing._get(self.db, 'portfolio')
        big = [h for h in pf['holdings'] if h['symbol'] == self.big]
        self.assertEqual(len(big), 1)
        self.assertGreaterEqual(big[0]['qty'], 1)
        self.assertEqual(big[0]['day'], self.fill)                                 # filled at the next open

    def test_reset_refused_while_a_refresh_runs(self):
        swing._set_status(self.db, True, 'fetching')
        self.assertFalse(swing.reset_model_portfolio(self.db)['ok'])


class CncPayloadTest(unittest.TestCase):
    def test_cnc_market_payload_and_no_resend_on_timeout(self):
        from server import broker_orders as bo
        sent = []

        class Fy:
            def place_order(self, data):
                sent.append(data)
                return {'s': 'ok', 'id': '2512150001'}
        with patch.object(bo, '_model', return_value=Fy()):
            oid = bo.place_delivery_order('APPX-200', 'tok', symbol='NSE:INFY-EQ', side='SELL', qty=3, order_tag='sw7')
        self.assertEqual(oid, '2512150001')
        self.assertEqual(sent[0], {'symbol': 'NSE:INFY-EQ', 'qty': 3, 'type': 2, 'side': -1, 'productType': 'CNC',
                                   'limitPrice': 0, 'stopPrice': 0, 'validity': 'DAY', 'disclosedQty': 0,
                                   'offlineOrder': False, 'orderTag': 'sw7'})

        class Boom:
            def place_order(self, data):
                sent.append(data)
                raise ConnectionError('reset')
        with patch.object(bo, '_model', return_value=Boom()):
            with self.assertRaises(bo.BrokerUncertain):
                bo.place_delivery_order('APPY-200', 'tok', symbol='NSE:INFY-EQ', side='BUY', qty=1)
        self.assertEqual(len(sent), 2)                                            # sent once, never resent
        with self.assertRaises(bo.OrderError):
            bo.place_delivery_order('APPZ-200', 'tok', symbol='NSE:INFY-EQ', side='LONG', qty=1)


if __name__ == '__main__':
    unittest.main()
