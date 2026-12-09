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
        with patch.object(tr, '_live_creds', return_value=('A', 'T')), \
             patch('server.broker_orders.modify_live_order') as mod:
            self.assertIsNone(tr._modify_live_leg(Mock(), Mock(), self._o(), kind='stop', price=94.0))
            kw = dict(mod.call_args.kwargs); self.assertTrue(kw.pop('symbol').startswith('NSE:'))
            self.assertEqual(kw, {'order_type': 3, 'stop_price': 94.0})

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
