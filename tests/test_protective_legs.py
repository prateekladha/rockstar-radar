"""B1 — app-managed protective legs: a real SL-market stop + a limit target on the OPPOSITE side of the
position, placed after a live entry fills. The stop order is what guarantees a broker-side stop."""
import unittest
from unittest.mock import Mock, patch

from server import broker_orders as bo
from server import order_engine as oe


class PlaceExitLegTest(unittest.TestCase):
    def _capture(self, **kw):
        fy = Mock(); fy.place_order.return_value = {'s': 'ok', 'id': 'LEG1'}
        with patch.object(bo, '_model', return_value=fy):
            oid = bo.place_exit_leg('A', 'T', **kw)
        return oid, fy.place_order.call_args[0][0]

    def test_long_stop_is_sl_market_sell(self):
        oid, data = self._capture(symbol='NSE:X-EQ', pos_side='LONG', qty=10, kind='stop', price=95.0)
        self.assertEqual(oid, 'LEG1')
        self.assertEqual(data['type'], 3)          # SL-Market
        self.assertEqual(data['side'], -1)          # SELL to exit a long
        self.assertEqual(data['stopPrice'], 95.0)

    def test_long_target_is_limit_sell(self):
        _, data = self._capture(symbol='NSE:X-EQ', pos_side='LONG', qty=10, kind='target', price=110.0)
        self.assertEqual(data['type'], 1)           # limit
        self.assertEqual(data['side'], -1)
        self.assertEqual(data['limitPrice'], 110.0)

    def test_short_stop_is_buy(self):
        _, data = self._capture(symbol='NSE:X-EQ', pos_side='SHORT', qty=10, kind='stop', price=105.0)
        self.assertEqual((data['type'], data['side'], data['stopPrice']), (3, 1, 105.0))  # BUY to exit short

    def test_stop_price_tick_aligned(self):
        # FYERS rejects non-tick prices; the stop must snap to the ₹0.05 grid.
        _, data = self._capture(symbol='NSE:X-EQ', pos_side='LONG', qty=10, kind='stop', price=310.13)
        self.assertEqual(data['stopPrice'], 310.15)

    def test_target_price_tick_aligned(self):
        _, data = self._capture(symbol='NSE:X-EQ', pos_side='LONG', qty=10, kind='target', price=222.13)
        self.assertEqual(data['limitPrice'], 222.15)


class ProtectiveLegsTest(unittest.TestCase):
    def _o(self, stop=95.0, target=110.0, stop_id=None):
        o = Mock(); o.symbol = 'NSE:X-EQ'; o.side = 'LONG'; o.qty = 10; o.stop = stop; o.target = target
        o.stop_order_id = stop_id; o.target_order_id = None; o.note = 'n'
        return o

    def test_places_both_legs(self):
        o = self._o()
        with patch.object(oe, '_fy_symbol', lambda s: s), \
             patch('server.broker_orders.place_exit_leg', side_effect=['SID', 'TID']):
            ok = oe._place_protective_legs('A', 'T', o)
        self.assertTrue(ok)
        self.assertEqual((o.stop_order_id, o.target_order_id), ('SID', 'TID'))

    def test_idempotent_when_already_protected(self):
        o = self._o(stop_id='EXISTING'); o.target_order_id = 'TGT'
        with patch('server.broker_orders.place_exit_leg') as p:
            self.assertTrue(oe._place_protective_legs('A', 'T', o))
            p.assert_not_called()

    def test_no_stop_returns_false(self):
        self.assertFalse(oe._place_protective_legs('A', 'T', self._o(stop=None)))

    def test_stop_leg_failure_leaves_unprotected(self):
        from server.broker_orders import OrderError
        o = self._o()
        with patch.object(oe, '_fy_symbol', lambda s: s), \
             patch('server.broker_orders.place_exit_leg', side_effect=OrderError('rej')):
            self.assertFalse(oe._place_protective_legs('A', 'T', o))
        self.assertIsNone(o.stop_order_id)


if __name__ == '__main__':
    unittest.main()
