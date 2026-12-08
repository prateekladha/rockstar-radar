"""smc_dynamic_target RR floor: re-aiming the target toward the nearest liquidity must not pull it in
past min_rr (vs the structural stop). Regression for the live NATIONALUM SHORT (entry 304.8, stop
310.13, target pulled to 303.2 = 0.30 RR)."""
import unittest

from server.order_engine import _floor_dyn_target


class DynTargetFloorTest(unittest.TestCase):
    def test_nationalum_short_capped_to_floor(self):
        # entry 304.8, stop 310.13 -> risk 5.33. nearest liquidity 303.2 -> RR 0.30. Floor 1.0 caps the
        # target at 304.8 - 1.0*5.33 = 299.47 (RR exactly 1.0), never the 0.30-RR 303.2.
        nt = _floor_dyn_target(304.8, 310.13, 'SHORT', 303.2, 1.0)
        self.assertAlmostEqual(nt, 299.47, places=2)
        self.assertAlmostEqual((304.8 - nt) / (310.13 - 304.8), 1.0, places=3)   # RR == floor

    def test_short_far_target_untouched(self):
        # A target already beyond the floor (RR 2.0) is left alone — the floor only pulls NEARER targets back.
        nt = _floor_dyn_target(304.8, 310.13, 'SHORT', 294.14, 1.0)   # ~2R target
        self.assertAlmostEqual(nt, 294.14, places=2)

    def test_long_capped_to_floor(self):
        # LONG entry 100, stop 95 -> risk 5. nearest liquidity 101 -> RR 0.2. Floor 1.0 -> target 105.
        self.assertAlmostEqual(_floor_dyn_target(100.0, 95.0, 'LONG', 101.0, 1.0), 105.0, places=6)

    def test_long_far_target_untouched(self):
        self.assertAlmostEqual(_floor_dyn_target(100.0, 95.0, 'LONG', 112.0, 1.0), 112.0, places=6)

    def test_floor_zero_disables(self):
        # min_rr <= 0 -> no floor (old behavior): the near liquidity target passes through unchanged.
        self.assertEqual(_floor_dyn_target(304.8, 310.13, 'SHORT', 303.2, 0), 303.2)

    def test_missing_risk_returns_input(self):
        self.assertEqual(_floor_dyn_target(304.8, 304.8, 'SHORT', 303.2, 1.0), 303.2)   # stop == ref


if __name__ == '__main__':
    unittest.main()
