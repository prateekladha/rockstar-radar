"""B4 — orphan reconciliation: a live order whose place call failed/timed out, but whose order actually
landed at the broker (matched by our orderTag rr<id>), is adopted back so the real position is managed."""
import unittest
from unittest.mock import Mock, patch

from server import order_engine as oe


class OrphanAdoptTest(unittest.TestCase):
    def _sync(self, order, book):
        own = Mock(app_id='A', token_enc=b'x')
        db = Mock(); db.query.return_value.filter.return_value.all.return_value = []  # no extra rejected rows
        with patch.object(oe.scanners, '_own_broker', return_value=own), \
             patch.object(oe.scanners, '_token_is_fresh_today', return_value=True), \
             patch('server.crypto.decrypt', return_value='TOK'), \
             patch('server.broker_orders.fetch_orderbook', return_value=book), \
             patch('server.broker_orders.fetch_positions', return_value={}):
            return oe._sync_live(db, Mock(), [order])

    def _orphan(self):
        o = Mock(); o.id = 5; o.broker_order_id = None; o.mode = 'live'; o.status = 'rejected'
        o.stop_order_id = None; o.target_order_id = None; o.note = 'n'; o.symbol = 'NSE:X-EQ'
        return o

    def test_adopts_orphan_by_tag(self):
        o = self._orphan()
        self._sync(o, {'BRK9': {'status': 'pending', 'traded_price': None, 'tag': 'rr5'}})
        self.assertEqual((o.broker_order_id, o.status), ('BRK9', 'pending'))

    def test_no_adopt_when_tag_mismatch(self):
        o = self._orphan()
        self._sync(o, {'BRK9': {'status': 'pending', 'traded_price': None, 'tag': 'rr999'}})
        self.assertIsNone(o.broker_order_id)       # different order, not ours

    def test_no_adopt_when_already_has_id(self):
        o = self._orphan(); o.broker_order_id = 'ALREADY'
        self._sync(o, {'BRK9': {'status': 'pending', 'traded_price': None, 'tag': 'rr5'}})
        self.assertEqual(o.broker_order_id, 'ALREADY')


if __name__ == '__main__':
    unittest.main()
