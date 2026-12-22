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

    def test_the_actual_view_shows_fyers_even_while_the_account_trades_on_paper(self):
        # 2026-12-22: switched to Paper, the Actual page fell back to the app's estimate (17 Dec -6,840 instead of FYERS's -318)
        self.user.trading_mode = 'paper'; self.db.commit()
        self.assertTrue(self.pnl(15, 50)['live_view'])
        with patch('radar.utils.now_ist', return_value=datetime(2026, 12, 17, 15, 50, tzinfo=IST)), patch('server.order_engine._price_map', return_value={}):
            self.assertFalse(trading.compute_pnl(self.db, self.user, 'paper')['live_view'])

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

    def _pnl(self, cached, mode='live'):
        from unittest.mock import Mock, patch
        from server import fyers_pnl as fp
        from server.routers import trading
        with patch.object(fp, 'broker_state', return_value='ok'), patch.object(fp, 'warm_snapshot_async') as warm, \
                patch.object(fp, 'refresh_async', return_value=False), patch.object(fp, 'today_row', return_value=None), \
                patch('server.scanners._own_broker', return_value=Mock(app_id='A')), \
                patch('server.broker_orders.broker_pnl_cached', return_value=cached), \
                patch.object(trading, '_capital_today', return_value=None), \
                patch('server.order_engine._price_map', return_value={}):
            trading.compute_pnl(self.db, self.user, mode)
        return warm

    def test_no_figure_cached_starts_one_read(self):
        self._pnl(None).assert_called_once()

    def test_a_cached_figure_starts_none(self):
        self._pnl({'eq_total': 996.3, 'eq_realized': 996.3, 'eq_unrealized': 0.0,
                   'as_of': '2026-12-17T17:55:00'}).assert_not_called()

    def test_the_paper_tab_never_reads_but_the_actual_tab_does_even_for_a_paper_account(self):
        self._pnl(None, 'paper').assert_not_called()
        self.user.trading_mode = 'paper'; self.db.commit()                    # 2026-12-22: the Actual tab is the real account
        self._pnl(None, 'live').assert_called_once()
        self._pnl(None, 'paper').assert_not_called()


class CurrentSessionTest(unittest.TestCase):
    """The owner's case (2026-12-18 00:15 IST): after midnight the live Trades page must still show the session that
    just ended - 17 Dec: FYERS realised +996.30 (MARUTI +2,211.00, POLICYBZR -1,214.70), app rows -6,371.65 - not an
    empty new calendar day."""
    NOW = datetime(2026, 12, 18, 0, 15, tzinfo=IST)

    def setUp(self):
        from server import fyers_pnl
        self.fp = fyers_pnl
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool,
                                    future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()
        for sym, pnl in (('POLICYBZR', -4100.0), ('MARUTI', -2271.65)):           # the app's rows on the 17th: -6,371.65
            self.db.add(Order(user_id=self.user.id, symbol=f'NSE:{sym}-EQ', side='LONG', qty=10, entry=100.0,
                              fill_price=100.0, exit_price=90.0, mode='live', sim=0, status='closed', source='fyers',
                              gross_pnl=pnl, pnl=pnl, closed_at=datetime(2026, 12, 17, 5, 0)))
        self.db.commit()

    def tearDown(self):
        self.db.close(); self.engine.dispose()

    def snapshot(self, per=None):
        per = {'MARUTI': {'realized': 2211.0, 'unrealized': 0.0, 'net_qty': 0, 'ltp': 11000.0},
               'POLICYBZR': {'realized': -1214.7, 'unrealized': 0.0, 'net_qty': 0, 'ltp': 1230.0}} if per is None else per
        re = round(sum(v['realized'] for v in per.values()), 2)
        return {'eq_realized': re, 'eq_unrealized': 0.0, 'eq_total': re, 'eq_per_symbol': per,
                'as_of': datetime(2026, 12, 17, 18, 44).isoformat()}                 # read 00:14 IST on the 18th

    def pnl(self, *, snap, broker, now=None):
        now = now or self.NOW
        from unittest.mock import Mock
        with patch('radar.utils.now_ist', return_value=now), patch.object(trading, '_capital_today', return_value=None), \
                patch('server.order_engine._price_map', return_value={}), \
                patch('server.fyers_pnl.refresh_async', return_value=False), \
                patch('server.fyers_pnl.broker_state', return_value=broker), \
                patch('server.scanners._own_broker', return_value=Mock(app_id='A')), \
                patch('server.broker_orders.broker_pnl_cached', return_value=snap), \
                patch('server.fyers_pnl.warm_snapshot_async', return_value=False) as warm:
            out = trading.compute_pnl(self.db, self.user, 'live')
        out['_warm_calls'] = warm.call_count
        return out

    def test_logged_in_after_midnight_the_page_shows_the_17_dec_session_with_fyers_figure(self):
        p = self.pnl(snap=self.snapshot(), broker='ok')
        self.assertEqual((p['session_day'], p['session_is_today']), ('2026-12-17', False))
        self.assertEqual((p['broker_pnl']['eq_realized'], p['broker_pnl']['eq_unrealized']), (996.3, 0.0))
        self.assertEqual((p['app_realised_today'], p['app_today_gross']), (-6371.65, -6371.65))   # of which app trades
        self.assertLess(p['app_today_net'], -6371.65)
        # ... and the figure is kept for when the login expires or FYERS clears its positions
        t = p['fyers_today']
        self.assertEqual((t['day'], t['gross'], t['source'], t['final']), ('2026-12-17', 996.3, 'positions', False))

    def test_not_logged_in_after_midnight_the_stored_provisional_row_is_shown(self):
        self.pnl(snap=self.snapshot(), broker='ok')                                # 00:15: stored while logged in
        p = self.pnl(snap=None, broker='no_login', now=self.NOW.replace(hour=6))   # 06:00: the token is gone
        self.assertEqual((p['session_day'], p['session_is_today'], p['broker_pnl']), ('2026-12-17', False, None))
        t = p['fyers_today']
        self.assertEqual((t['gross'], t['realized'], t['unrealized'], t['source']), (996.3, 996.3, 0.0, 'positions'))
        self.assertEqual(p['app_realised_today'], -6371.65)

    def test_positions_already_cleared_and_nothing_stored_gives_app_only_figures_for_the_17_dec_session(self):
        p = self.pnl(snap=self.snapshot(per={}), broker='ok')
        self.assertIsNone(p['broker_pnl'])                                         # never "FYERS 0.00" for a session that traded
        self.assertIsNone(p['fyers_today'])
        self.assertEqual(p['fyers_state'], 'cleared')                              # the page can say WHY there is no figure
        self.assertIsNone(self.pnl(snap=None, broker='ok')['fyers_state'])         # (nothing read yet is not "cleared")
        self.assertEqual((p['session_day'], p['session_is_today']), ('2026-12-17', False))
        self.assertEqual((p['app_realised_today'], p['app_today_gross']), (-6371.65, -6371.65))
        self.assertEqual(self.db.query(self.fp.FyersDayPnl).count(), 0)            # and nothing is stored from an empty list

    def test_a_missing_snapshot_is_asked_for_at_any_hour_when_logged_in(self):
        self.assertEqual(self.pnl(snap=None, broker='ok')['_warm_calls'], 1)
        self.assertEqual(self.pnl(snap=None, broker='no_login')['_warm_calls'], 0)

    def test_when_the_next_session_opens_the_page_moves_to_it(self):
        p = self.pnl(snap=None, broker='ok', now=self.NOW.replace(hour=9, minute=0))
        self.assertEqual((p['session_day'], p['session_is_today'], p['app_realised_today']), ('2026-12-18', True, 0.0))
        # a snapshot read before 09:00 (the 17th's positions) is not the 18th's figure
        p = self.pnl(snap=self.snapshot(), broker='ok', now=self.NOW.replace(hour=9, minute=2))
        self.assertIsNone(p['broker_pnl'])

    def test_weekend_the_page_stays_on_fridays_session(self):
        p = self.pnl(snap=None, broker='no_login', now=datetime(2026, 12, 20, 11, 0, tzinfo=IST))   # Sunday
        self.assertEqual((p['session_day'], p['session_is_today']), ('2026-12-18', False))

    def test_paper_view_is_still_the_calendar_day(self):
        self.user.trading_mode = 'paper'; self.db.commit()
        with patch('radar.utils.now_ist', return_value=self.NOW), patch.object(trading, '_capital_today', return_value=None), \
                patch('server.order_engine._price_map', return_value={}):
            p = trading.compute_pnl(self.db, self.user, 'paper')
        self.assertEqual((p['session_day'], p['session_is_today'], p['live_view']), ('2026-12-18', True, False))

