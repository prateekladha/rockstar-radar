"""Unit 1 — the auto→order bridge. PAPER vs REAL is decided solely by the user's existing `trading_mode`
(no separate opt-in flag). A live order ALWAYS requires a protective stop (B1)."""
import unittest
from unittest.mock import Mock, patch

from server import broker_orders as bo
from server import order_engine as oe
from server.broker_orders import OrderError
from tests.tick_fixture import install_tick_map, clear_tick_map


class PlaceAutoOrderTest(unittest.TestCase):
    def setUp(self):
        oe._ENTRY_COOLDOWN.clear()      # a rejection in one test must not block the same symbol in the next
        self._tick = install_tick_map()   # the live path pauses (returns None) without the symbol master

    def tearDown(self):
        clear_tick_map(self._tick)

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

    def test_live_entry_pauses_without_the_symbol_master(self):
        # Regression for CI run 49482924615: with no symbol master tick_sizes_loaded() is False, so the
        # live path raises BrokerUnavailable and _place_auto_order returns None. The old tests then read
        # o.mode / o.id on that None -> AttributeError: 'NoneType' object has no attribute 'mode'/'id'.
        clear_tick_map(self._tick)
        try:
            self.assertFalse(bo.tick_sizes_loaded())
            with patch.object(oe, '_fy_symbol', lambda s: s), \
                 patch('server.broker_orders.place_live_order', return_value='BRK123') as p:
                o = self._call(self._u())
            self.assertIsNone(o)            # the guard pauses the entry, exactly as designed
            p.assert_not_called()           # the broker is never reached without a price master
        finally:
            self._tick = install_tick_map()   # restore for the rest of the test
        self.assertTrue(bo.tick_sizes_loaded())
        with patch.object(oe, '_fy_symbol', lambda s: s), \
             patch('server.broker_orders.place_live_order', return_value='BRK123') as p:
            o = self._call(self._u())
        self.assertIsNotNone(o)             # the same call now places a real order (o.mode / o.id reachable)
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
