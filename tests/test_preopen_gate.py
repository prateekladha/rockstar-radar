"""Pre-open entry gate: auto-trades (SMC especially) must NOT open during the NSE pre-open auction
(09:00-09:15), where ticks are indicative prints, not tradeable prices. Regression for SMC entries
observed at 09:01-09:05 IST."""
import unittest
from datetime import datetime
from unittest.mock import patch

from server.order_engine import _before_session_open
from radar.utils import IST


def _at(hh, mm):
    return datetime(2026, 12, 7, hh, mm, 0, tzinfo=IST)


class PreOpenGateTest(unittest.TestCase):
    def _gate(self, hh, mm, cfg=None, sdata=None, sim=False):
        with patch('radar.utils.now_ist', return_value=_at(hh, mm)):
            return _before_session_open(sdata or {}, cfg or {}, sim=sim)

    def test_blocks_during_preopen(self):
        # 09:01-09:14 are pre-open (auction) -> blocked.
        for mm in (0, 1, 5, 10, 14):
            self.assertTrue(self._gate(9, mm), f'09:{mm:02d} should be gated (pre-open)')

    def test_allows_at_and_after_open(self):
        # 09:15 is the regular open; from here ticks are tradeable -> allowed.
        self.assertFalse(self._gate(9, 15))
        self.assertFalse(self._gate(9, 30))
        self.assertFalse(self._gate(11, 0))

    def test_respects_configured_open_range_start(self):
        cfg = {'open_range_start': '09:30'}
        self.assertTrue(self._gate(9, 20, cfg=cfg))    # before the configured open
        self.assertFalse(self._gate(9, 35, cfg=cfg))   # after it

    def test_not_applied_in_sim(self):
        # Sim runs on an accelerated wall clock -> the real-time pre-open gate never applies.
        self.assertFalse(self._gate(9, 1, sim=True))


if __name__ == '__main__':
    unittest.main()
