"""Unit 3 (B3) — kill-switch LIVE flatten: on a daily-loss breach, close open LIVE positions and cancel
working LIVE orders at the broker. A broker-cred failure is noted, not raised."""
import unittest
from unittest.mock import Mock, patch

from server import order_engine as oe


def _chain(result):
    q = Mock(); q.filter.return_value = q; q.all.return_value = result
    return q


def _order(status, bid='BRK1'):
    o = Mock(); o.user_id = 1; o.symbol = 'NSE:X-EQ'; o.side = 'LONG'; o.qty = 10
    o.status = status; o.broker_order_id = bid; o.note = 'n'; o.stop_order_id = o.target_order_id = None
    return o


class FlattenLiveTest(unittest.TestCase):
    def _run(self, orders, creds=True):
        db = Mock(); db.query.return_value = _chain(orders)
        broker = Mock()
        own = Mock(app_id='A', token_enc=b'x') if creds else None
        with patch.object(oe.scanners, '_own_broker', return_value=own), \
             patch.object(oe.scanners, '_token_is_fresh_today', return_value=creds), \
             patch('server.crypto.decrypt', return_value='TOKEN' if creds else None), \
             patch('server.broker_orders.square_off_live', broker.sq), \
             patch('server.broker_orders.cancel_live_order', broker.cancel), \
             patch.object(oe, '_fy_symbol', lambda s: s):
            n = oe._flatten_user_live(db, Mock(), 'daily loss limit hit')
        return n, broker

    def test_flattens_open_and_pending(self):
        opn, pend = _order('open'), _order('pending')
        n, broker = self._run([opn, pend])
        self.assertEqual(n, 2)
        broker.sq.assert_called_once()
        broker.cancel.assert_called_once()
        self.assertEqual((opn.status, pend.status), ('closed', 'cancelled'))

    def test_no_creds_marks_failed_not_raise(self):
        opn = _order('open')
        n, broker = self._run([opn], creds=False)
        self.assertEqual(n, 0)
        broker.sq.assert_not_called()
        self.assertEqual(opn.status, 'open')            # unchanged; note records the failure
        self.assertIn('FAILED', opn.note)

    def test_no_live_orders_noop(self):
        self.assertEqual(self._run([])[0], 0)


if __name__ == '__main__':
    unittest.main()
