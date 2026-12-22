"""The plain sentences about the owner's own trades: right groups, right sums, honest about small numbers."""
import unittest
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from server import lessons
from server.models import Base, Order, User
from server.routers import insights, trading


def row(net, charges=100, risk=2000, limit=2000, minute=600, who='ORB'):
    return dict(net=net, charges=charges, risk=risk, limit=limit, minute=minute, who=who)


def text(d, key):
    return next((x['text'] for x in d['lines'] if x['key'] == key), None)


class LessonsTest(unittest.TestCase):
    def test_the_sentences(self):
        d = lessons.build([row(-5000, risk=8000, minute=557, who='you'), row(1000), row(-500, who='SMC')])
        self.assertEqual(text(d, 'size'), '1 trade risked clearly more than today\'s limit for one trade: −₹5,000. The 2 trades at or near it: +₹500.')
        self.assertEqual(text(d, 'early'), '1 trade in the first 15 minutes: −₹5,000. The 2 trades after that: +₹500.')
        self.assertEqual(text(d, 'who'), 'ORB: +₹1,000 (1 trade). SMC: −₹500 (1 trade). Placed by you: −₹5,000 (1 trade).')
        self.assertEqual(text(d, 'balance'), 'Your average win is ₹1,000 and your average loss ₹2,750. With these you must win 73 in 100 '
                                             'to break even; you win 33.')
        self.assertEqual(text(d, 'charges'), 'Charges took ₹300, about ₹100 a trade. Before them the result was −₹4,200, after them −₹4,500.')
        self.assertTrue(all(x['few'] for x in d['lines'] if x['key'] != 'charges'))

    def test_it_also_says_when_big_trades_did_well_and_drops_early_sign_with_enough_trades(self):
        d = lessons.build([row(100, risk=5000)] * 30 + [row(-10)] * 30)
        self.assertIn("30 trades risked clearly more than today's limit for one trade: +₹3,000", text(d, 'size'))
        self.assertFalse(next(x for x in d['lines'] if x['key'] == 'size')['few'])

    def test_no_line_without_something_to_compare(self):
        self.assertEqual(lessons.build([]), {'trades': 0, 'lines': []})
        d = lessons.build([row(100, risk=None, limit=None, minute=None, charges=0)])
        self.assertEqual(d, {'trades': 1, 'lines': []})
        self.assertIsNone(text(lessons.build([row(0), row(0)]), 'balance'))

    def test_from_real_rows_and_never_mixing_paper_with_live(self):
        eng = create_engine('sqlite://'); Base.metadata.create_all(eng); db = sessionmaker(bind=eng, future=True)()
        u = User(email='u@x', name='U', trading_mode='live', household_id=1); db.add(u); db.commit()
        at = datetime(2026, 12, 21, 3, 50)                                       # 09:20 IST
        mk = lambda **k: db.add(Order(**{**dict(user_id=u.id, symbol='X', side='LONG', qty=100, entry=100.0, fill_price=100.0, stop=99.0,
            init_stop=90.0, exit_price=95.0, status='closed', mode='live', sim=0, source='fyers', filled_at=at, created_at=at, pnl=-500.0,
            gross_pnl=-500.0), **k}))
        mk(); mk(source='auto_smc', side='SHORT', init_stop=101.0, exit_price=98.0, pnl=200.0, gross_pnl=200.0, filled_at=datetime(2026, 12, 21, 6, 0))
        mk(mode='paper', pnl=9999.0); mk(status='cancelled', exit_price=None); mk(init_stop=120.0, source='auto'); mk(exit_price=None); db.commit()
        with patch.object(trading, '_risk_limit', side_effect=lambda d, us, o: ((50.0 if o.source == 'auto_smc' else 500.0), 1, 1)):
            d = insights.lessons(user=u, db=db, mode='live')
            rows = lessons.rows_from(db, u, db.query(Order).filter_by(mode='live', status='closed').filter(Order.exit_price.isnot(None)).order_by(Order.id).all(), 'live')
        self.assertEqual(d['trades'], 3)
        self.assertEqual([(r['risk'], r['limit'], r['minute'], r['who']) for r in rows], [(1000.0, 500.0, 560, 'you'), (100.0, 50.0, 690, 'SMC'), (None, 500.0, 560, 'ORB')])
        self.assertTrue(all(r['charges'] > 0 for r in rows))                     # live: FYERS's gross less estimated charges
        self.assertAlmostEqual(rows[0]['net'] + rows[0]['charges'], -500.0)

        with patch.object(trading, '_risk_limit', return_value=(500.0, 1, 1)):   # another account's page, or practice: no limit line
            self.assertIsNone(text(insights.lessons(user=u, db=db, mode='paper'), 'size'))
            u.sim_enabled = True
            self.assertEqual({r['minute'] for r in lessons.rows_from(db, u, db.query(Order).all(), 'live')}, {None})

    def test_the_first_stop_counts_not_the_moved_one_and_unknown_ones_are_left_out(self):
        from server.models import DecisionLog
        eng = create_engine('sqlite://'); Base.metadata.create_all(eng); db = sessionmaker(bind=eng, future=True)()
        u = User(email='u@x', name='U', trading_mode='live', household_id=1); db.add(u); db.commit()
        for final, exit_, merged in ((95.0, 95.0, 0), (99.0, 110.0, 0), (104.0, 110.0, 1), (95.0, 95.0, 0)):
            o = Order(user_id=u.id, symbol='X', side='LONG', qty=300, entry=100.0, fill_price=100.0, stop=final, exit_price=exit_, status='closed',
                      mode='live', sim=0, source='auto', fyers_merged=merged, pnl=(exit_ - 100) * 300, gross_pnl=(exit_ - 100) * 300, filled_at=datetime(2026, 12, 21, 5, 0))
            db.add(o); db.commit()
            if o.id < 4:
                db.add(DecisionLog(user_id=u.id, order_id=o.id, kind='fill', data={'stop': 95.0}))
                db.add(DecisionLog(user_id=u.id, order_id=o.id, kind='stop_edit', data={'stop': final}))
        db.commit()
        with patch.object(trading, '_risk_limit', return_value=(2000.0, 1, 1)):
            rows = lessons.rows_from(db, u, db.query(Order).order_by(Order.id).all(), 'live')
        self.assertEqual([r['risk'] for r in rows], [1500.0, 1500.0, 1500.0, None])
        self.assertEqual([r['who'] for r in rows], ['ORB', 'ORB', 'both', 'ORB'])
        rows[0]['risk'] = 9000.0
        self.assertIn('(1 trade left out: the first stop was not recorded.)', text(lessons.build(rows), 'size'))
        self.assertIn('Started by the app, enlarged by you: ', text(lessons.build(rows), 'who'))

    def test_near_zero_and_equal_figures(self):
        self.assertIsNone(text(lessons.build([row(1), row(-1)]), 'balance'))
        t = text(lessons.build([row(1000)] * 9 + [row(-825)] * 11), 'balance')
        self.assertIn('you must win 45.2 in 100 to break even; you win 45.0.', t)



class OnTheRowsTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://'); Base.metadata.create_all(eng); self.db = sessionmaker(bind=eng, future=True)()
        self.u = User(email='u@x', name='U', trading_mode='live', household_id=1); self.db.add(self.u); self.db.commit()
        lessons._LIMITS.clear()
        from server import reach
        self.asked = []
        for p in (patch.object(trading, '_risk_limit', side_effect=lambda d, u, o: (self.asked.append(o.source) or (400.0 if o.source == 'auto_smc' else 1000.0), 1, 1)),
                  patch.object(reach, 'for_ticket', side_effect=lambda db, i, ref=None: {'n': 7, 'what': 'target', 'ref': ref}),
                  patch('server.order_engine._price_map', return_value={'X': 101.0})):
            p.start(); self.addCleanup(p.stop)

    def add(self, **k):
        o = Order(**{**dict(user_id=self.u.id, symbol='X', side='LONG', qty=100, entry=100.0, stop=95.0, target=110.0, status='open', mode='live', sim=0,
                            source='auto', order_type='limit', fill_price=100.0), **k})
        self.db.add(o); self.db.commit(); return o

    def test_open_working_and_awaiting_rows(self):
        self.add(qty=300); self.add(qty=300, booked_qty=200); self.add(stop=103.0, qty=9999); self.add(side='SHORT', stop=105.0, target=90.0, qty=300)
        self.add(status='pending', qty=300, fill_price=None); self.add(status='awaiting', qty=100, source='auto_smc', order_type='market', fill_price=None)
        s = trading.trades_snapshot(self.db, self.u, 'live')
        pos = {i['id']: i for i in s['positions']['items']}
        self.assertEqual([pos[k].get('too_big') for k in (1, 2, 3, 4)], [{'risk': 1500, 'limit': 1000}, None, None, {'risk': 1500, 'limit': 1000}])
        self.assertEqual(pos[1]['reach']['ref'], 101.0)                          # an open position: from the price now
        [w] = s['working']['items']; self.assertEqual((w['reach']['ref'], w['too_big']['risk']), (100.0, 1500))
        [a] = s['awaiting']['items']; self.assertEqual((a['reach']['ref'], a['too_big']), (None, {'risk': 500, 'limit': 400}))
        self.assertEqual(len(self.asked), 2)                                     # the limit: once per kind, not per row
        trading.trades_snapshot(self.db, self.u, 'live'); self.assertEqual(len(self.asked), 2)
        self.assertEqual([i.get('too_big') for i in trading.positions(user=self.u, db=self.db, mode='live')['items'] if i['id'] == 1], [{'risk': 1500, 'limit': 1000}])
        self.assertTrue(trading.working_orders(user=self.u, db=self.db, mode='live')['items'][0]['reach'])

    def test_no_limit_line_on_another_accounts_page_and_no_crash(self):
        self.add(qty=300, mode='paper')
        self.assertNotIn('too_big', trading.trades_snapshot(self.db, self.u, 'paper')['positions']['items'][0])
        self.assertEqual(lessons.on_rows(self.db, self.u, [{'id': 1, 'side': 'LONG', 'kind': 'exit', 'qty': 5}, {'id': 2, 'stop': 'x', 'entry': 5, 'qty': 1}], 'working', 'live')[0],
                         {'id': 1, 'side': 'LONG', 'kind': 'exit', 'qty': 5})

    def test_a_failing_hint_never_takes_the_page_down(self):
        self.add(qty=300)
        def broken(*a, **k):
            from sqlalchemy.exc import SQLAlchemyError
            try:
                self.db.add(Order(id=1, user_id=self.u.id, symbol='X')); self.db.flush()     # leaves the session needing a rollback
            except SQLAlchemyError:
                pass
            raise RuntimeError('db')
        self.add(qty=100, status='pending'); self.add(qty=100, status='awaiting')
        def swallowed(*a, **k):
            try:
                broken()
            except RuntimeError:
                return None
        for how in (broken, swallowed):
            with self.subTest(how=how.__name__), patch('server.reach.for_ticket', side_effect=how):
                s = trading.trades_snapshot(self.db, self.u, 'live')
                self.assertEqual([len(s[k]['items']) for k in ('positions', 'working', 'awaiting')], [1, 1, 1])
                self.assertEqual((s['positions']['items'][0]['qty'], 'pnl' in s), (300, True))
            self.db.rollback()
        with patch.object(lessons, '_on_rows', side_effect=RuntimeError('x')):
            self.assertEqual(len(trading.positions(user=self.u, db=self.db, mode='live')['items']), 1)

    def test_a_waiting_stop_order_is_measured_from_its_trigger_but_sized_from_its_limit(self):
        [i] = lessons.on_rows(self.db, self.u, [{'side': 'LONG', 'kind': 'entry', 'entry': 101.0, 'trigger': 100.0, 'stop': 99.0, 'target': 103.0, 'qty': 700}], 'working', 'live')
        self.assertEqual((i['reach']['ref'], i['too_big']['risk']), (100.0, 1400))
        self.u.sim_enabled = True
        self.assertNotIn('reach', lessons.on_rows(self.db, self.u, [{'side': 'LONG', 'entry': 101.0, 'stop': 99.0, 'qty': 7}], 'working', 'live')[0])

    def test_at_night_the_last_known_balance_is_used(self):
        from types import SimpleNamespace as N
        from server.models import AccountDay
        for day, mode, money in (('2026-12-18', 'live', 80000.0), ('2026-12-21', 'live', 100000.0), ('2026-12-21', 'paper', 9e6), ('2026-12-22', 'live', 0.0)):
            self.db.add(AccountDay(user_id=self.u.id, day=day, mode=mode, intraday=money))
        self.db.add(AccountDay(user_id=99, day='2026-12-22', mode='live', intraday=5e6)); self.db.commit()
        o = N(source='manual')
        with patch.object(trading, '_risk_limit', return_value=(None, 1.5, None)):
            self.assertEqual(lessons.known_limit(self.db, self.u, o), 1500.0)
            self.add(qty=600); self.assertEqual(trading.trades_snapshot(self.db, self.u, 'live')['positions']['items'][0]['too_big'], {'risk': 3000, 'limit': 1500})
        with patch.object(trading, '_risk_limit', return_value=(None, 0.0, None)):       # no rule set: no limit
            self.assertIsNone(lessons.known_limit(self.db, self.u, o))
        with patch.object(trading, '_risk_limit', return_value=(2000.0, 1.5, None)):     # today's figure always wins
            self.assertEqual(lessons.known_limit(self.db, self.u, o), 2000.0)

    def test_history_rows(self):
        at = datetime(2026, 12, 21, 3, 50)
        self.add(status='closed', exit_price=95.0, init_stop=95.0, qty=300, filled_at=at, pnl=-1500.0, fyers_merged=1)
        self.add(status='closed', exit_price=101.0, init_stop=95.0, qty=100, filled_at=datetime(2026, 12, 21, 6, 0), pnl=100.0)
        self.add(status='cancelled')
        rows = trading.list_orders(user=self.u, db=self.db, q='', status='', side='', mode='live', sort='time', page=1, page_size=20)['items']
        self.assertEqual({r['id']: r.get('learned') for r in rows}, {1: ["Over today's limit (risked ₹1,500)", 'Before 9:30', 'Enlarged by you'], 2: None, 3: None})
        with patch.object(lessons, 'rows_from', side_effect=RuntimeError('db')):
            self.assertEqual(len(trading.list_orders(user=self.u, db=self.db, q='', status='', side='', mode='live', sort='time', page=1, page_size=20)['items']), 3)



class FyersMarginOnThePageTest(unittest.TestCase):
    def test_free_margin_is_what_fyers_says_and_the_page_survives_without_it(self):
        from server import broker_orders as bo, capital, order_engine as oe
        eng = create_engine('sqlite://'); Base.metadata.create_all(eng); db = sessionmaker(bind=eng, future=True)()
        u = User(email='u@x', name='U', trading_mode='live', household_id=1); db.add(u); db.commit()
        snap = {'total': 175000.0, 'intraday': 157000.0, 'cash_sod': 166196.0, 'swing_share_pct': 10, 'swing_target': 17500.0, 'swing_value': 8600.0, 'swing_reserved': 8900.0}
        with patch.object(capital, 'snapshot', return_value=snap), patch.object(oe, 'committed_margin', return_value=16170.0), \
                patch.object(oe, '_live_creds', return_value=('A', 'T')), patch.object(bo, '_pnl_cache_get', return_value=None):
            with patch.object(bo, 'fetch_funds', return_value=-397.0) as f:
                c = trading._capital_today(db, u, 'live')
            self.assertEqual((c['broker_free'], c['broker_used'], c['used'], c['free']), (-397, 166593, 16170, 140830))
            self.assertEqual(f.call_args.kwargs, {'max_age': 60})
            with patch.object(bo, 'fetch_funds', side_effect=bo.OrderError('down')):
                c = trading._capital_today(db, u, 'live')
            self.assertEqual((c['broker_free'], c['free']), (None, 140830))
            with patch.object(bo, 'fetch_funds') as f:
                self.assertIsNone(trading._capital_today(db, u, 'paper')); f.assert_not_called()


if __name__ == '__main__':
    unittest.main()
