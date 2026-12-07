"""Per-strategy capital split (order_engine._strategy_budget / _split_on).

Replaces the wall-clock orb_capital_reserve: ORB and SMC each get a FIXED, non-expiring share of
buying power so neither can starve the other (the failure we hit live — SMC at 100% of capital,
ORB locked out of every RETEST_READY entry). Pure budget math; the DB-backed _committed_for is a
trivial per-source sum covered by integration, not here."""
import unittest

from server.order_engine import _split_budgets, _split_on, _strategy_budget

CFG = {'capital_split_enabled': False, 'orb_capital_frac': 0.5}


class CapitalSplitTest(unittest.TestCase):
    def test_off_gives_full_capital_to_each(self):
        self.assertFalse(_split_on({}, CFG))
        self.assertEqual(_strategy_budget({}, CFG, 100000, 'auto'), 100000)
        self.assertEqual(_strategy_budget({}, CFG, 100000, 'auto_smc'), 100000)

    def test_on_splits_by_frac(self):
        cfg = dict(CFG, capital_split_enabled=True, orb_capital_frac=0.5)
        self.assertTrue(_split_on({}, cfg))
        self.assertEqual(_strategy_budget({}, cfg, 100000, 'auto'), 50000)       # ORB
        self.assertEqual(_strategy_budget({}, cfg, 100000, 'auto_smc'), 50000)   # SMC

    def test_asymmetric_frac(self):
        cfg = dict(CFG, capital_split_enabled=True, orb_capital_frac=0.4)
        self.assertEqual(_strategy_budget({}, cfg, 100000, 'auto'), 40000)
        self.assertEqual(_strategy_budget({}, cfg, 100000, 'auto_smc'), 60000)

    def test_frac_clamped_to_0_1(self):
        hi = dict(CFG, capital_split_enabled=True, orb_capital_frac=1.3)
        self.assertEqual(_strategy_budget({}, hi, 100000, 'auto'), 100000)       # clamped to 1.0
        self.assertEqual(_strategy_budget({}, hi, 100000, 'auto_smc'), 0)
        lo = dict(CFG, capital_split_enabled=True, orb_capital_frac=-0.2)
        self.assertEqual(_strategy_budget({}, lo, 100000, 'auto'), 0)            # clamped to 0.0

    def test_per_user_settings_override_config(self):
        # user opts into the split with their own frac even when config default is off
        sdata = {'capital_split_enabled': True, 'orb_capital_frac': 0.3}
        self.assertTrue(_split_on(sdata, CFG))
        self.assertEqual(_strategy_budget(sdata, CFG, 100000, 'auto'), 30000)
        self.assertEqual(_strategy_budget(sdata, CFG, 100000, 'auto_smc'), 70000)


def _b(capital, orb_committed, smc_committed, orb_demand, smc_demand=True, frac=0.5):
    return _split_budgets({}, {'orb_capital_frac': frac}, capital, orb_committed, smc_committed,
                          orb_demand, smc_demand)


class DemandAwareSplitTest(unittest.TestCase):
    """The demand-aware release: ORB keeps its floor while it has demand; its idle share goes to SMC
    when ORB is quiet; and SMC that borrowed can never force an over-commit of total capital."""

    def test_demand_present_is_a_hard_split(self):
        self.assertEqual(_b(100000, 0, 0, orb_demand=True), (50000, 50000))

    def test_quiet_orb_releases_full_capital_to_smc(self):
        orb, smc = _b(100000, 0, 0, orb_demand=False)
        self.assertEqual(orb, 50000)       # ORB floor still available if a signal appears
        self.assertEqual(smc, 100000)      # but SMC may use ALL of it while ORB is quiet (no idle)

    def test_quiet_orb_smc_gets_capital_minus_orb_committed(self):
        _, smc = _b(100000, 30000, 0, orb_demand=False)
        self.assertEqual(smc, 70000)       # SMC uses all capital ORB isn't holding

    def test_smc_borrow_cannot_overcommit_when_orb_demand_returns(self):
        # SMC committed 80k during a quiet window; ORB demand returns. ORB floor is 50k but only 20k is
        # free -> capped to 20k so ORB + SMC can't exceed capital. Floor restores as SMC frees margin.
        orb, smc = _b(100000, 0, 80000, orb_demand=True)
        self.assertEqual(orb, 20000)
        self.assertLessEqual(orb + 80000, 100000)

    def test_asymmetric_frac(self):
        self.assertEqual(_b(100000, 0, 0, orb_demand=True, frac=0.4), (40000, 60000))

    def test_quiet_smc_releases_its_share_to_orb(self):
        # SMC has no live setups -> ORB may use SMC's idle share too (symmetric to the ORB-quiet case).
        orb, smc = _b(100000, 0, 0, orb_demand=True, smc_demand=False)
        self.assertEqual(orb, 100000)      # ORB can use all capital while SMC is quiet
        self.assertEqual(smc, 50000)       # SMC floor still there if a setup appears

    def test_quiet_smc_orb_gets_capital_minus_smc_committed(self):
        orb, _s = _b(100000, 0, 20000, orb_demand=True, smc_demand=False)
        self.assertEqual(orb, 80000)       # ORB budget = all capital SMC isn't holding

    def test_both_quiet_no_idle_either_way(self):
        orb, smc = _b(100000, 0, 0, orb_demand=False, smc_demand=False)
        self.assertEqual((orb, smc), (100000, 100000))   # each may use all free capital; the gate stops double-spend

    def test_both_at_floor_caps_budget_to_free_capital(self):
        # Both fully committed to their floors -> each budget equals its floor; the gate (budget −
        # committed) then yields 0 available, so total can't exceed capital.
        orb, smc = _b(100000, 50000, 50000, orb_demand=True, smc_demand=True)
        self.assertEqual((orb, smc), (50000, 50000))


if __name__ == '__main__':
    unittest.main()
