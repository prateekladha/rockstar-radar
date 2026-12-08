"""Unit 2 (B2) — live auto square-off: at the cutoff, cancel working LIVE orders and square off open LIVE
positions AT THE BROKER. Before the cutoff (and without feed-close), it does nothing."""
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

from server import order_engine as oe
from radar.utils import IST


def _chain(result):
    """A SQLAlchemy query stub where filter_by/filter chain and .all() returns `result`."""
    q = Mock()
    q.filter_by.return_value = q
    q.filter.return_value = q
    q.all.return_value = result
    return q


def _order(status, side='LONG', bid='BRK1'):
    o = Mock(); o.user_id = 1; o.symbol = 'NSE:X-EQ'; o.side = side; o.qty = 10
    o.status = status; o.broker_order_id = bid; o.note = 'n'; o.stop_order_id = o.target_order_id = None
    return o


class SquareOffLiveTest(unittest.TestCase):
    def _run(self, orders, at_hhmm):
        db = Mock(); db.query.return_value = _chain(orders)
        user = Mock(); user.settings.data = {'square_off_time': '15:15'}
        db.get.return_value = user
        at = datetime(2026, 12, 8, int(at_hhmm[:2]), int(at_hhmm[3:]), tzinfo=IST)
        broker = Mock()
        with patch('radar.utils.now_ist', return_value=at), \
             patch.object(oe.scanners, 'radar_state', return_value={}), \
             patch.object(oe.scanners, '_own_broker', return_value=Mock(app_id='A', token_enc=b'x')), \
             patch.object(oe.scanners, '_token_is_fresh_today', return_value=True), \
             patch('server.crypto.decrypt', return_value='TOKEN'), \
             patch('server.broker_orders.square_off_live', broker.sq), \
             patch('server.broker_orders.cancel_live_order', broker.cancel), \
             patch.object(oe, '_fy_symbol', lambda s: s):
            n = oe._square_off_live(db)
        return n, broker

    def test_before_cutoff_does_nothing(self):
        o = _order('open')
        n, broker = self._run([o], '14:00')
        self.assertEqual(n, 0)
        broker.sq.assert_not_called()
        self.assertEqual(o.status, 'open')

    def test_at_cutoff_squares_off_open_and_cancels_pending(self):
        opn, pend = _order('open'), _order('pending')
        n, broker = self._run([opn, pend], '15:20')
        self.assertEqual(n, 2)
        broker.sq.assert_called_once()        # the open position
        broker.cancel.assert_called_once()    # the working order
        self.assertEqual((opn.status, pend.status), ('closed', 'cancelled'))

    def test_no_live_orders_noop(self):
        n, broker = self._run([], '15:30')
        self.assertEqual(n, 0)


if __name__ == '__main__':
    unittest.main()
