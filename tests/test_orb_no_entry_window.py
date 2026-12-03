"""ORB midday no-entry window (_in_no_entry_window) — backtest showed 12:00-13:00 is a dead zone for ORB."""
import unittest
from datetime import datetime
from unittest import mock

from radar.utils import IST
from server.order_engine import _in_no_entry_window

CFG = {'orb_no_entry_start': '12:00', 'orb_no_entry_end': '13:00'}


def _at(hh, mm):
    return datetime(2026, 12, 3, hh, mm, tzinfo=IST)


class NoEntryWindowTest(unittest.TestCase):
    def _check(self, hh, mm, cfg=CFG, sim=False):
        with mock.patch('radar.utils.now_ist', return_value=_at(hh, mm)):
            return _in_no_entry_window({}, cfg, sim=sim)

    def test_inside_window_blocks(self):
        self.assertTrue(self._check(12, 0))    # start inclusive
        self.assertTrue(self._check(12, 30))

    def test_outside_window_allows(self):
        self.assertFalse(self._check(11, 59))
        self.assertFalse(self._check(13, 0))   # end exclusive
        self.assertFalse(self._check(10, 0))

    def test_sim_never_blocks(self):
        self.assertFalse(self._check(12, 30, sim=True))

    def test_empty_window_disabled(self):
        self.assertFalse(self._check(12, 30, cfg={'orb_no_entry_start': '', 'orb_no_entry_end': ''}))


if __name__ == '__main__':
    unittest.main()
