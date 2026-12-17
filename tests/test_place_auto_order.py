"""Unit 1 — the auto→order bridge. PAPER vs REAL is decided solely by the user's existing `trading_mode`
(no separate opt-in flag). A live order ALWAYS requires a protective stop (B1)."""
import unittest
from unittest.mock import Mock, patch

from server import order_engine as oe
from server.broker_orders import OrderError


class PlaceAutoOrderTest(unittest.TestCase):
    def setUp(self):
        oe._ENTRY_COOLDOWN.clear()      # a rejection in one test must not block the same symbol in the next

    def _u(self, trading_mode='live', sim=False):
        u = Mock(); u.id = 1; u.trading_mode = trading_mode; u.sim_enabled = sim
        return u

    def _call(self, u, stop=5.0, app_id='A', token='T'):
        return oe._place_auto_order(Mock(), u, symbol='NSE:X-EQ', side='LONG', qty=10, entry=100.0,
                                    stop=stop, target=110.0, order_type='market', source='auto',
                                    margin_used=50.0, note='t', sdata={}, cfg={}, app_id=app_id, token=token)

    def test_paper_when_mode_paper(self):
        self.assertEqual(self._call(self._u(trading_mode='paper')).mode, 'paper')

    def test_paper_when_no_creds(self):
        self.assertEqual(self._call(self._u(), app_id=None).mode, 'paper')

    def test_never_live_in_sim(self):
        self.assertEqual(self._call(self._u(sim=True)).mode, 'paper')

    def test_live_refused_without_stop(self):
        self.assertIsNone(self._call(self._u(), stop=None))  # B1

    def test_live_places_real_order(self):
        with patch.object(oe, '_fy_symbol', lambda s: s), \
             patch('server.broker_orders.place_live_order', return_value='BRK123') as p:
            o = self._call(self._u())
        self.assertEqual((o.mode, o.broker_order_id), ('live', 'BRK123'))
        p.assert_called_once()

    def test_live_rejection_marks_rejected(self):
        with patch.object(oe, '_fy_symbol', lambda s: s), \
             patch('server.broker_orders.place_live_order', side_effect=OrderError('nope')):
            o = self._call(self._u())
        self.assertEqual((o.mode, o.status), ('live', 'rejected'))

    def test_live_entry_pauses_without_the_symbol_master_and_places_with_it(self):
        # PR #110's case: CI runners have no cached FYERS symbol master (data/nse_symbols.csv is git-ignored), so
        # tick_sizes_loaded() was False, the live path paused the entry and returned None, and these tests crashed on
        # o.mode / o.id. tests/conftest.py now gives every test a sample master; this pins both sides of the guard.
        from pathlib import Path
        from server import broker_orders as bo
        bo._TICK_MAP.clear(); bo._TICK_MTIME = None
        with patch.object(bo, '_tick_master_paths', return_value=[Path('/nonexistent/nse_symbols.csv')]), \
             patch.object(oe, '_fy_symbol', lambda s: s), \
             patch('server.broker_orders.place_live_order', return_value='BRK123') as p:
            self.assertFalse(bo.tick_sizes_loaded())
            self.assertIsNone(self._call(self._u()))       # no price master: the entry pauses, as designed
            p.assert_not_called()                           # the broker is never reached without one
        bo._TICK_MAP.clear(); bo._TICK_MTIME = None         # back to the conftest sample master
        with patch.object(oe, '_fy_symbol', lambda s: s), \
             patch('server.broker_orders.place_live_order', return_value='BRK123') as p:
            self.assertTrue(bo.tick_sizes_loaded())
            o = self._call(self._u())
        self.assertEqual((o.mode, o.broker_order_id), ('live', 'BRK123'))
        p.assert_called_once()

    def test_semi_awaits_confirm_no_broker_call(self):
        # exec_mode='semi' on a live user: the row is awaiting and the broker is NOT hit yet.
        with patch('server.broker_orders.place_live_order') as p:
            o = oe._place_auto_order(Mock(), self._u(), symbol='NSE:X-EQ', side='LONG', qty=10, entry=100.0,
                                     stop=5.0, target=110.0, order_type='market', source='auto',
                                     margin_used=50.0, note='t', sdata={}, cfg={}, app_id='A', token='T',
                                     exec_mode='semi')
        self.assertEqual((o.mode, o.status), ('live', 'awaiting'))
        p.assert_not_called()


if __name__ == '__main__':
    unittest.main()
