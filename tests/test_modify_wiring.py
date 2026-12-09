"""#6: when a LIVE position's target is re-aimed (dynamic target / manual edit), the real broker TARGET
leg must move too — a DB-only change would leave the old leg working at the broker."""
import unittest
from unittest.mock import Mock, patch

from server import order_engine as oe


class ModifyLiveTargetsTest(unittest.TestCase):
    def _pos(self):
        p = Mock(); p.target_order_id = 'TID7'; p.target = 222.15; p.note = 'n'
        return p

    def test_moves_broker_target_leg(self):
        own = Mock(app_id='A', token_enc=b'x')
        with patch.object(oe.scanners, '_own_broker', return_value=own), \
             patch.object(oe.scanners, '_token_is_fresh_today', return_value=True), \
             patch('server.crypto.decrypt', return_value='TOK'), \
             patch('server.broker_orders.modify_live_order') as mod:
            db = Mock()
            oe._modify_live_targets(db, Mock(), [self._pos()])
            mod.assert_called_once()
            kw = dict(mod.call_args.kwargs); self.assertTrue(kw.pop('symbol').startswith('NSE:'))
            self.assertEqual(kw, {'order_type': 1, 'limit_price': 222.15})

    def test_no_creds_skips_and_keeps_stop(self):
        with patch.object(oe.scanners, '_own_broker', return_value=None), \
             patch('server.broker_orders.modify_live_order') as mod:
            oe._modify_live_targets(Mock(), Mock(), [self._pos()])
            mod.assert_not_called()   # can't reach broker -> retry next pass; stop leg still protects

    def test_broker_rejection_is_noted_not_raised(self):
        from server.broker_orders import OrderError
        own = Mock(app_id='A', token_enc=b'x'); p = self._pos()
        with patch.object(oe.scanners, '_own_broker', return_value=own), \
             patch.object(oe.scanners, '_token_is_fresh_today', return_value=True), \
             patch('server.crypto.decrypt', return_value='TOK'), \
             patch('server.broker_orders.modify_live_order', side_effect=OrderError('rej')):
            oe._modify_live_targets(Mock(), Mock(), [p])
            self.assertIn('TARGET MODIFY FAILED', p.note)


if __name__ == '__main__':
    unittest.main()
