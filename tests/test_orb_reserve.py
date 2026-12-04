"""ORB-priority capital reservation math (server.order_engine._reserve_amount) — the decaying hold-back
that stops early SMC fills from starving later ORB retests."""
import unittest

from server.order_engine import _hhmm_min, _reserve_amount, _orb_reserve_for_smc

OPEN, UNTIL = 9 * 60 + 15, 11 * 60   # 09:15 .. 11:00


class ReserveMathTest(unittest.TestCase):
    def test_full_at_open_then_linear_decay_to_zero(self):
        self.assertAlmostEqual(_reserve_amount(100000, 0.5, OPEN, UNTIL, OPEN, True), 50000)   # open: full
        self.assertAlmostEqual(_reserve_amount(100000, 0.5, OPEN, UNTIL, UNTIL, True), 0.0)    # close: none
        mid = (OPEN + UNTIL) // 2
        self.assertAlmostEqual(_reserve_amount(100000, 0.5, OPEN, UNTIL, mid, True), 25000, delta=500)

    def test_zero_when_no_orb_demand(self):
        self.assertEqual(_reserve_amount(100000, 0.5, OPEN, UNTIL, OPEN, False), 0.0)

    def test_zero_outside_window(self):
        self.assertEqual(_reserve_amount(100000, 0.5, OPEN, UNTIL, OPEN - 10, True), 0.0)   # pre-open
        self.assertEqual(_reserve_amount(100000, 0.5, OPEN, UNTIL, UNTIL + 30, True), 0.0)  # after cutoff

    def test_zero_when_disabled_or_degenerate(self):
        self.assertEqual(_reserve_amount(0, 0.5, OPEN, UNTIL, OPEN, True), 0.0)       # no capital
        self.assertEqual(_reserve_amount(100000, 0.0, OPEN, UNTIL, OPEN, True), 0.0)  # frac 0

    def test_live_wrapper_off_by_default(self):
        self.assertEqual(_orb_reserve_for_smc({}, {}, 100000, '09:15', True), 0.0)   # flag off => 0
        on = _orb_reserve_for_smc({}, {'orb_capital_reserve': True, 'orb_reserve_frac': 0.5,
                                       'open_range_start': '09:15', 'orb_reserve_until': '11:00'},
                                  100000, '09:15', True)
        self.assertAlmostEqual(on, 50000)

    def test_hhmm_min(self):
        self.assertEqual(_hhmm_min('09:15', 0), 555)
        self.assertEqual(_hhmm_min('bad', 42), 42)


if __name__ == '__main__':
    unittest.main()
