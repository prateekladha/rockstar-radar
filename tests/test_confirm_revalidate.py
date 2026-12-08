"""#6: a SEMI live ticket is re-validated at CONFIRM time — stale signal (price moved to/through the
stop or past the target), insufficient broker margin, or over the max_broker_capital_pct cap all block
the fire before any real order is placed."""
import unittest
from unittest.mock import Mock, patch

from server.routers import trading as tr


class RevalidateConfirmTest(unittest.TestCase):
    def _o(self, side='LONG', stop=95.0, target=110.0, qty=10):
        o = Mock(); o.symbol = 'NSE:X-EQ'; o.side = side; o.stop = stop; o.target = target; o.qty = qty
        return o

    def _user(self, pct=100):
        u = Mock(); u.settings = Mock(data={'max_broker_capital_pct': pct})
        return u

    def _run(self, o, user, *, cmp_=100.0, funds=100000.0, m_total=5000.0, m_avail=50000.0, committed=0.0):
        db = Mock()
        # the cumulative-margin query: db.query(Order).filter(...).all() -> existing live positions
        existing = [Mock(margin_used=committed)] if committed else []
        db.query.return_value.filter.return_value.all.return_value = existing
        with patch('server.order_engine._price_map', return_value={'X': cmp_}), \
             patch('server.broker_orders.fetch_funds', return_value=funds), \
             patch('server.broker_orders.fetch_order_margin',
                   return_value={'margin_total': m_total, 'margin_avail': m_avail}):
            return tr._revalidate_live_confirm(db, user, o, 'A', 'T')

    def test_valid_ticket_passes(self):
        self.assertIsNone(self._run(self._o(), self._user()))

    def test_stale_long_stop_through_price(self):
        err = self._run(self._o(side='LONG', stop=101.0), self._user(), cmp_=100.0)
        self.assertEqual(err.status_code, 409)

    def test_stale_short_stop_through_price(self):
        err = self._run(self._o(side='SHORT', stop=99.0, target=90.0), self._user(), cmp_=100.0)
        self.assertEqual(err.status_code, 409)

    def test_price_past_target_is_stale(self):
        err = self._run(self._o(side='LONG', stop=95.0, target=99.0), self._user(), cmp_=100.0)
        self.assertEqual(err.status_code, 409)

    def test_insufficient_margin_blocks(self):
        err = self._run(self._o(), self._user(), m_total=60000.0, m_avail=50000.0)
        self.assertEqual(err.status_code, 400)

    def test_exceeds_capital_cap_blocks(self):
        err = self._run(self._o(), self._user(pct=50), funds=100000.0, m_total=60000.0, m_avail=100000.0)
        self.assertEqual(err.status_code, 400)   # cap = 50% of 100k = 50k < 60k needed

    def test_cumulative_margin_over_cap_blocks(self):
        # 30k already blocked on live positions + 25k this order = 55k > cap 50k (pct 50% of 100k funds)
        err = self._run(self._o(), self._user(pct=50), funds=100000.0, m_total=25000.0,
                        m_avail=100000.0, committed=30000.0)
        self.assertEqual(err.status_code, 400)

    def test_cumulative_margin_within_cap_passes(self):
        self.assertIsNone(self._run(self._o(), self._user(pct=50), funds=100000.0, m_total=15000.0,
                                    m_avail=100000.0, committed=30000.0))   # 45k <= 50k

    def test_no_price_skips_staleness_but_still_checks_funds(self):
        self.assertIsNone(self._run(self._o(), self._user(), cmp_=None))   # no CMP -> funds OK -> pass