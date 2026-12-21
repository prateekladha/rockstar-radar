"""How often a target is really reached (shown on tickets), and the message when a position risks more than the limit."""
import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from server import order_engine as oe, reach
from server.models import Order
from server.routers import trading
from radar.utils import IST
from tests.test_one_book import BUY, SELL, X, OneBookTest

AT = lambda h, m=0: datetime(2026, 12, 22, h, m, tzinfo=IST)


class ReachTest(unittest.TestCase):
    def test_the_table_is_whole_and_sensible(self):
        d = reach._table()
        for grid in d['by_time']:
            self.assertEqual((len(grid), {len(r) for r in grid}), (len(d['target']), {len(d['stop'])}))
            for r, r2 in zip(grid, grid[1:]):
                self.assertTrue(all(a >= b for a, b in zip(r, r2)))              # farther target: never more often
            for r in grid:
                self.assertTrue(all(a <= b for a, b in zip(r, r[1:])))           # farther stop: never less often
        for t, t2 in zip(d['by_time'], d['by_time'][1:]):
            self.assertGreaterEqual(t[7][6] + .01, t2[7][6])                     # later in the day: less often

    def test_values_between_and_beyond_the_grid(self):
        d = reach._table()
        # 100 with a 2% daily range: target +1 = 0.5 of it, stop -1 = 0.5 (between the measured 0.4 and 0.5)
        i, j = d['target'].index(.5), d['stop'].index(.5)
        self.assertAlmostEqual(reach.chance(100, 99, 101, 2, 570), d['by_time'][0][i][j])
        self.assertAlmostEqual(reach.chance(100, 101, 99, 2, 570), d['by_time'][0][i][j])       # a short: the same
        mid = reach.chance(100, 99, 101, 2, 577.5)
        self.assertAlmostEqual(mid, (d['by_time'][0][i][j] + d['by_time'][1][i][j]) / 2)
        self.assertEqual(reach.chance(100, 99, 150, 2, 570), d['by_time'][0][-1][j])
        self.assertLessEqual(reach.chance(100, 99, 101, 2, 540), 1)

    def test_nothing_is_said_when_it_cannot_be(self):
        for a in ((100, 99, 98, 2, 600), (100, 100, 101, 2, 600), (100, 99, 101, None, 600), (100, 99, 101, 0, 600), (None, 99, 101, 2, 600),
                  (100, 99, 101, 2, 900), (100, 99, 100, 2, 600), (0, 0, 0, 2, 600)):
            self.assertIsNone(reach.chance(*a), a)

    def test_a_ticket(self):
        t = dict(symbol='NSE:X-EQ', side='LONG', order_type='market', entry=100, ltp=100.5, stop=99, target=103)
        with patch.object(reach, '_atr', return_value=2.0):
            r = reach.for_ticket(None, t, AT(10))
            self.assertEqual(r, {'n': round(reach.chance(100.5, 99, 103, 2, 600) * 100), 'what': 'target'})
            lim = reach.for_ticket(None, {**t, 'order_type': 'limit'}, AT(10))
            self.assertEqual(lim['n'], round(reach.chance(100, 99, 103, 2, 600) * 100))
            orb = reach.for_ticket(None, {**t, 'order_type': 'limit', 'target': None}, AT(10))
            self.assertEqual(orb, {'n': round(reach.chance(100, 99, 101, 2, 600) * 100), 'what': 'same'})
            self.assertIsNone(reach.for_ticket(None, {**t, 'stop': None, 'target': None}, AT(10)))
            for side, stop, price in (('LONG', 95, 94.8), ('LONG', 95, 95), ('SHORT', 105, 105.4)):       # past its stop: nothing to say
                self.assertIsNone(reach.for_ticket(None, {**t, 'side': side, 'stop': stop, 'target': None}, AT(10), ref=price))
            self.assertIsNotNone(reach.for_ticket(None, {**t, 'side': 'SHORT', 'stop': 105, 'target': None}, AT(10), ref=104))
            self.assertIsNone(reach.for_ticket(None, t, AT(8))); self.assertIsNotNone(reach.for_ticket(None, t, AT(9, 16)))
        with patch.object(reach, '_atr', side_effect=RuntimeError('db')):
            self.assertIsNone(reach.for_ticket(None, t, AT(10)))                 # the page never fails for it


class OverRiskTest(OneBookTest):
    def setUp(self):
        super().setUp()
        for d in (oe._RISK_ALERTED, oe._RISK_CHECKED, reach._ATR):
            d.clear()
        self.limit = 1000.0
        for p in (patch.object(trading, '_risk_limit', side_effect=lambda *a: (self.limit, 1.0, 1e5)),
                  patch.object(oe, '_RISK_CHECK_SECONDS', 0)):
            p.start(); self._patches.append(p)

    def told(self):
        return [c.args[2] for c in self.alerts.call_args_list if 'can lose about' in c.args[2]]

    def test_shares_added_in_fyers_that_take_it_over_the_limit(self):
        r = self.open_app_long(sym='X', qty=100, entry=100.0, stop=95.0)          # 500 at risk
        self.passes(2)
        self.assertEqual(self.told(), [])
        self.fy.manual(X, BUY, 200, 100.0); self.passes(4)                       # 300 shares: 1,500
        [m] = self.told()
        self.assertIn('X: this trade can lose about ₹1,500 if its stop is hit (300 shares, stop 95)', m)
        self.assertIn('Your limit for one trade is ₹1,000. With this stop, 200 shares would be within it.', m)
        self.passes(5)
        self.assertEqual(len(self.told()), 1)                                    # said once
        self.assertEqual((self.row(r).qty, self.row(r).status, self.row(r).stop), (300, 'open', 95.0))   # only a message

    def test_told_again_only_when_it_grows_or_comes_back(self):
        r = self.open_app_long(sym='X', qty=300, entry=100.0, stop=95.0); self.passes(1)
        def stop(v):
            self.row(r).stop = v; self.db.commit(); oe._alert_over_risk(self.db, self.user)
        stop(94.5); self.assertEqual(len(self.told()), 1)
        stop(93.0); self.assertEqual(len(self.told()), 2)
        stop(101.0); stop(98.0); self.assertEqual(len(self.told()), 2)           # in profit, or within the limit
        stop(95.0); self.assertEqual(len(self.told()), 2)                        # back over it, but minutes ago
        risk, at, back = oe._RISK_ALERTED[r.id]
        self.assertTrue(back)
        oe._RISK_ALERTED[r.id] = (risk, at - 901, back)
        stop(95.0); self.assertEqual(len(self.told()), 3)                        # the same risk as the first time: said again
        stop(95.0); self.assertEqual(len(self.told()), 3)

    def test_a_much_bigger_risk_is_told_at_once_even_after_a_dip(self):
        r = self.open_app_long(sym='X', qty=250, entry=100.0, stop=95.0); self.passes(1)      # 1,250
        self.assertEqual(len(self.told()), 1)
        self.row(r).stop = 95.4; self.db.commit(); oe._alert_over_risk(self.db, self.user)     # 1,150: counts as within
        o = self.row(r); o.stop, o.qty = 95.0, 1250; self.db.commit(); oe._alert_over_risk(self.db, self.user)
        self.assertEqual(len(self.told()), 2)
        self.assertIn('₹6,250', self.told()[1])

    def test_a_short_and_slightly_over_and_no_limit(self):
        self.fy.manual(X, SELL, 230, 100.0); self.fy.manual_order(X, BUY, 230, type=4, stop=105.0, limit=106.0)
        self.passes(3)                                                           # 1,150: under 20% over
        self.assertEqual(self.told(), [])
        self.limit = 900.0; self.passes(1); self.assertEqual(len(self.told()), 1)
        oe._RISK_ALERTED.clear(); self.limit = None; self.passes(2); self.assertEqual(len(self.told()), 1)

    def test_a_failure_here_never_stops_the_sync(self):
        r = self.open_app_long(sym='X', qty=300, entry=100.0, stop=95.0)
        with patch.object(oe, '_alert_over_risk', side_effect=RuntimeError('x')):
            self.passes(2)
        self.assertEqual(self.row(r).status, 'open')

    def test_a_database_failure_inside_the_check_leaves_the_session_usable(self):
        from sqlalchemy.exc import SQLAlchemyError
        r = self.open_app_long(sym='X', qty=300, entry=100.0, stop=95.0)
        for swallowed in (True, False):
            hit = []

            def fail(db, user, o):
                hit.append(1)
                try:
                    db.add(Order(id=o.id, user_id=user.id, symbol='X')); db.flush()   # refused: the session now needs a rollback
                except SQLAlchemyError:
                    if not swallowed:
                        raise
                return None, None, None
            with self.subTest(swallowed=swallowed), patch.object(trading, '_risk_limit', side_effect=fail):
                rows = self.rows(mode='live')
                oe._sync_live(self.db, self.user, rows)
                self.assertTrue(hit)
                self.db.commit()                                                 # as the engine's pass does next
                self.assertEqual((self.row(r).status, self.row(r).qty), ('open', 300))

    def test_the_ticket_list_and_the_live_push_carry_it(self):
        self.seed_atr('X')
        o = Order(user_id=self.user.id, symbol='X', side='LONG', qty=10, entry=100.0, stop=98.0, target=104.0, status='awaiting',
                  mode='live', sim=0, source='auto_smc', order_type='market')
        self.db.add(o); self.db.commit()
        with patch.object(oe, '_price_map', return_value={'X': 100.0}), patch('radar.utils.now_ist', return_value=AT(10)):
            snap = trading.trades_snapshot(self.db, self.user, 'live')['awaiting']['items'][0]
            page = trading.list_orders(user=self.user, db=self.db, q='', status='awaiting', side='', mode='live', sort='time', page=1, page_size=20)['items'][0]
        self.assertEqual(snap['reach'], {'n': round(reach.chance(100, 98, 104, 4, 600) * 100), 'what': 'target'})
        self.assertEqual(page['reach'], snap['reach'])
        json.dumps(snap['reach'])


del OneBookTest
if __name__ == '__main__':
    unittest.main()
