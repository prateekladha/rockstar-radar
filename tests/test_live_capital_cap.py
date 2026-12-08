"""Point 3 — broker-capital % cap, MARGIN-BLOCKED semantics: a LIVE user's TOTAL margin blocked across
live auto positions stays within max_broker_capital_pct% of actual broker funds. _live_margin_cap returns
the ₹ ceiling (or None = no cap); _gate_entry refuses an entry once committed + its margin exceeds it."""
import unittest
from unittest.mock import Mock, patch

from server import order_engine as oe


class LiveMarginCapTest(unittest.TestCase):
    def _cap(self, trading_mode, pct, funds=100000.0, creds=True):
        u = Mock(); u.trading_mode = trading_mode
        with patch('server.broker_orders.fetch_funds', return_value=funds):
            return oe._live_margin_cap(u, {'max_broker_capital_pct': pct}, {},
                                       'A' if creds else None, 'T' if creds else None)

    def test_paper_no_cap(self):
        self.assertIsNone(self._cap('paper', 50))

    def test_live_100pct_no_cap(self):
        self.assertIsNone(self._cap('live', 100))

    def test_live_cap_is_pct_of_funds(self):
        self.assertEqual(self._cap('live', 50, funds=100000.0), 50000.0)

    def test_no_creds_no_cap(self):
        self.assertIsNone(self._cap('live', 50, creds=False))

    def test_unreadable_funds_no_cap(self):
        u = Mock(); u.trading_mode = 'live'
        with patch('server.broker_orders.fetch_funds', side_effect=Exception('x')):
            self.assertIsNone(oe._live_margin_cap(u, {'max_broker_capital_pct': 50}, {}, 'A', 'T'))


class GateMarginCapTest(unittest.TestCase):
    CFG = {'paper_margin_gate': True, 'intraday_leverage_floor': 1.0}

    def _gate(self, *, committed, margin_cap, margin_total=40000.0, margin_avail=1_000_000.0):
        with patch('server.broker_orders.fetch_order_margin',
                   return_value={'margin_total': margin_total, 'margin_avail': margin_avail}):
            return oe._gate_entry(self.CFG, app_id='A', token='T', side='LONG', fy_symbol='NSE:X-EQ',
                                  qty=100, entry=1000.0, turnover_cr=1000.0, committed=committed,
                                  margin_cap=margin_cap)

    def test_within_cap_allows(self):
        # committed 5k + this 40k = 45k <= cap 50k -> fundable, returns the margin
        self.assertEqual(self._gate(committed=5000.0, margin_cap=50000.0), 40000.0)

    def test_over_cap_blocks(self):
        # committed 20k + this 40k = 60k > cap 50k -> blocked even though broker balance is huge
        self.assertIsNone(self._gate(committed=20000.0, margin_cap=50000.0))

    def test_no_cap_uses_broker_balance(self):
        self.assertEqual(self._gate(committed=20000.0, margin_cap=None), 40000.0)


if __name__ == '__main__':
    unittest.main()
