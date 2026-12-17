"""The P&L payload the Trades / Insights pages read for a LIVE account (server/routers/trading.compute_pnl): the
app's own figures for TODAY must not vanish when the session ends at 15:30."""
import unittest
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server.models import Base, Order, User
from server.routers import trading


class AppFiguresForTodayTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool,
                                    future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()
        # closed today at 10:00 IST (04:30 UTC): gross +550; and one closed YESTERDAY: gross -200
        self.db.add(Order(user_id=self.user.id, symbol='NSE:CIPLA-EQ', side='LONG', qty=10, entry=100.0, fill_price=100.0,
                          exit_price=155.0, mode='live', sim=0, status='closed', source='auto', gross_pnl=550.0, pnl=550.0,
                          closed_at=datetime(2026, 12, 17, 4, 30)))
        self.db.add(Order(user_id=self.user.id, symbol='NSE:ITC-EQ', side='LONG', qty=10, entry=100.0, fill_price=100.0,
                          exit_price=80.0, mode='live', sim=0, status='closed', source='auto', gross_pnl=-200.0, pnl=-200.0,
                          closed_at=datetime(2026, 12, 16, 4, 30)))
        self.db.commit()

    def tearDown(self):
        self.db.close(); self.engine.dispose()

    def pnl(self, hh, mm):
        now = datetime(2026, 12, 17, hh, mm, tzinfo=IST)
        with patch('radar.utils.now_ist', return_value=now), patch.object(trading, '_capital_today', return_value=None), \
                patch('server.order_engine._price_map', return_value={}), \
                patch('server.fyers_pnl.refresh_async', return_value=False):
            return trading.compute_pnl(self.db, self.user, 'live')

    def test_todays_app_figures_are_the_same_before_and_after_the_session_ends(self):
        seen = {}
        for hm in ((11, 0), (15, 29), (15, 35), (15, 50)):
            p = self.pnl(*hm)
            seen[hm] = (p['app_realised_today'], p['app_today_gross'], round(p['app_today_gross'] - p['app_today_net'], 2),
                        p['app_charges_est'])
            self.assertEqual(p['app_realised_today'], 550.0, hm)            # never 0.00 "all evening"
            self.assertEqual(p['app_today_gross'], 550.0, hm)
            self.assertGreater(p['app_charges_est'], 0.0, hm)               # the estimate on today's close
            self.assertAlmostEqual(p['app_today_net'], 550.0 - p['app_charges_est'], places=2, msg=hm)
        self.assertEqual(len(set(seen.values())), 1, seen)

    def test_yesterdays_closes_are_not_part_of_today(self):
        p = self.pnl(15, 50)
        self.assertEqual(p['app_realised_today'], 550.0)                    # not 350

    def test_the_charts_app_bar_is_net_of_estimated_charges_like_the_trades_page(self):
        from server.routers import insights
        now = datetime(2026, 12, 17, 15, 50, tzinfo=IST)
        with patch('radar.utils.now_ist', return_value=now), patch.object(insights, 'now_ist', return_value=now), \
                patch.object(trading, '_capital_today', return_value=None), patch.object(insights, 'seed_demo_orders'), \
                patch('server.order_engine._price_map', return_value={}), patch('server.fyers_pnl.refresh_async', return_value=False):
            out = insights.insights(user=self.user, db=self.db, mode='live')
            est = trading.compute_pnl(self.db, self.user, 'live')['app_charges_est']
        bars = {d['day']: d for d in out['daily_pnl']}
        self.assertEqual(bars['2026-12-17']['basis'], 'app')
        self.assertAlmostEqual(bars['2026-12-17']['pnl'], 550.0 - est, places=2)      # net, as it is labelled
        self.assertLess(bars['2026-12-16']['pnl'], -200.0)                            # yesterday's loss, less charges
        self.assertEqual((out['app_today_gross'], out['live_view']), (550.0, True))

    def test_the_payload_says_whether_fyers_has_been_logged_in_to_today(self):
        with patch('server.fyers_pnl.broker_state', return_value='no_login'):
            self.assertEqual(self.pnl(9, 5)['broker'], 'no_login')
        self.user.trading_mode = 'paper'
        now = datetime(2026, 12, 17, 9, 5, tzinfo=IST)
        with patch('radar.utils.now_ist', return_value=now), patch.object(trading, '_capital_today', return_value=None), \
                patch('server.order_engine._price_map', return_value={}):
            self.assertIsNone(trading.compute_pnl(self.db, self.user, 'paper')['broker'])

    def test_the_session_rule_for_the_headline_tiles_is_unchanged(self):
        before, after = self.pnl(15, 29), self.pnl(15, 35)
        self.assertEqual(before['running_pnl_gross'], 550.0)                # today's close is "running" in the session
        self.assertEqual(after['running_pnl_gross'], 0.0)                   # ... and "realised" once it has ended
        self.assertGreater(after['realised'], before['realised'])


if __name__ == '__main__':
    unittest.main()


class PageReadsFyersWhenItHasNoFigureTest(unittest.TestCase):
    """After the close nobody reads FYERS positions, so the live Trades page had no FYERS figure to show. With none
    cached it now starts one background read; with a figure cached it starts none."""

    def setUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from server.db import Base
        from server.models import User
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, future=True)()
        self.user = User(email='l@x', name='L', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()

    def _pnl(self, cached):
        from unittest.mock import Mock, patch
        from server import fyers_pnl as fp
        from server.routers import trading
        with patch.object(fp, 'broker_state', return_value='ok'), patch.object(fp, 'warm_snapshot_async') as warm, \
                patch.object(fp, 'refresh_async', return_value=False), patch.object(fp, 'today_row', return_value=None), \
                patch('server.scanners._own_broker', return_value=Mock(app_id='A')), \
                patch('server.broker_orders.broker_pnl_cached', return_value=cached), \
                patch.object(trading, '_capital_today', return_value=None), \
                patch('server.order_engine._price_map', return_value={}):
            trading.compute_pnl(self.db, self.user, 'live')
        return warm

    def test_no_figure_cached_starts_one_read(self):
        self._pnl(None).assert_called_once()

    def test_a_cached_figure_starts_none(self):
        self._pnl({'eq_total': 996.3, 'eq_realized': 996.3, 'eq_unrealized': 0.0,
                   'as_of': '2026-12-17T17:55:00'}).assert_not_called()

    def test_a_paper_view_never_reads(self):
        self.user.trading_mode = 'paper'; self.db.commit()
        self._pnl(None).assert_not_called()
