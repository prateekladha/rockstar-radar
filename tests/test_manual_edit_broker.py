"""#6: a manual stop/target edit on a LIVE position must move the REAL broker leg (not just the DB row).
_modify_live_leg does the broker modify first; a rejection returns an error so the DB never drifts."""
import unittest
from unittest.mock import Mock, patch

from server.routers import trading as tr


class ModifyLiveLegTest(unittest.TestCase):
    def _o(self, mode='live', status='open', stop_id='SID', tgt_id='TID'):
        o = Mock(); o.mode = mode; o.status = status; o.stop_order_id = stop_id; o.target_order_id = tgt_id
        return o

    def test_paper_order_no_broker_call(self):
        with patch('server.broker_orders.modify_live_order') as mod:
            self.assertIsNone(tr._modify_live_leg(Mock(), Mock(), self._o(mode='paper'), kind='stop', price=95.0))
            mod.assert_not_called()

    def test_live_working_order_without_leg_no_call(self):
        with patch('server.broker_orders.modify_live_order') as mod:
            o = self._o(status='pending', stop_id=None)
            self.assertIsNone(tr._modify_live_leg(Mock(), Mock(), o, kind='stop', price=95.0))
            mod.assert_not_called()

    def test_live_stop_moves_broker_leg(self):
        row = {'status': 'pending', 'type': 3, 'stop_price': 95.0, 'limit_price': 0}
        with patch.object(tr, '_live_creds', return_value=('A', 'T')), \
             patch('server.broker_orders.fetch_orderbook', return_value={'SID': row}), \
             patch('server.broker_orders.modify_live_order') as mod:
            self.assertIsNone(tr._modify_live_leg(Mock(), Mock(), self._o(), kind='stop', price=94.0))
            kw = dict(mod.call_args.kwargs); self.assertTrue(kw.pop('symbol').startswith('NSE:'))
            self.assertEqual(kw, {'order_type': 3, 'stop_price': 94.0, 'qty': None})

    def test_live_stop_limit_moves_both_prices_keeping_the_gap(self):
        # FYERS turned our SL-M into an SL-Limit: trigger 3057.6, limit 3011.8 (gap -45.8). Moving the trigger to
        # 3070 must send type 4 with the limit moved by the same gap.
        row = {'status': 'pending', 'type': 4, 'stop_price': 3057.6, 'limit_price': 3011.8}
        with patch.object(tr, '_live_creds', return_value=('A', 'T')), \
             patch('server.broker_orders.fetch_orderbook', return_value={'SID': row}), \
             patch('server.broker_orders.modify_live_order') as mod:
            self.assertIsNone(tr._modify_live_leg(Mock(), Mock(), self._o(), kind='stop', price=3070.0))
            kw = dict(mod.call_args.kwargs); kw.pop('symbol')
            self.assertEqual(kw['order_type'], 4); self.assertEqual(kw['stop_price'], 3070.0)
            self.assertAlmostEqual(kw['limit_price'], 3024.2, places=6); self.assertIsNone(kw['qty'])

    def test_a_triggered_stop_cannot_be_moved(self):
        row = {'status': 'pending', 'type': 1, 'stop_price': 0, 'limit_price': 1496.5}
        with patch.object(tr, '_live_creds', return_value=('A', 'T')), \
             patch('server.broker_orders.fetch_orderbook', return_value={'SID': row}), \
             patch('server.broker_orders.modify_live_order') as mod:
            r = tr._modify_live_leg(Mock(), Mock(), self._o(), kind='stop', price=1500.0)
            self.assertEqual(r.status_code, 409)
            mod.assert_not_called()

    def test_live_target_moves_broker_leg(self):
        with patch.object(tr, '_live_creds', return_value=('A', 'T')), \
             patch('server.broker_orders.modify_live_order') as mod:
            tr._modify_live_leg(Mock(), Mock(), self._o(), kind='target', price=150.0)
            kw = dict(mod.call_args.kwargs); self.assertTrue(kw.pop('symbol').startswith('NSE:'))
            self.assertEqual(kw, {'order_type': 1, 'limit_price': 150.0})

    def test_no_broker_connection_returns_error(self):
        with patch.object(tr, '_live_creds', return_value=(None, None)):
            err = tr._modify_live_leg(Mock(), Mock(), self._o(), kind='stop', price=94.0)
            self.assertEqual(err.status_code, 400)

    def test_broker_rejection_returns_error(self):
        from server.broker_orders import OrderError
        with patch.object(tr, '_live_creds', return_value=('A', 'T')), \
             patch('server.broker_orders.modify_live_order', side_effect=OrderError('nope')):
            err = tr._modify_live_leg(Mock(), Mock(), self._o(), kind='target', price=150.0)
            self.assertEqual(err.status_code, 400)


if __name__ == '__main__':
    unittest.main()
