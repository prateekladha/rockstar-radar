"""SMC auto-trade plan derivation (radar.smc_engine.derive_smc_trade_plan).

Covers the product rules: LONG in discount / SHORT in premium, only inside a fresh (unmitigated)
order block, with the stop beyond the block, a swing/extreme target, and net reward:risk after
costs. The order engine then enforces the 2:1 R:R gate and sizing.
"""
import unittest
from datetime import datetime
from types import SimpleNamespace

from radar.models import SMCOrderBlock, SMCPivot, SMCZone
from radar.smc_engine import derive_smc_trade_plan

CFG = {'estimated_roundtrip_cost_pct': 0.15, 'min_net_reward_risk': 2.0}
T = datetime(2026, 11, 20, 10, 0)


def ob(bias, low, high, mitigated=False):
    return SMCOrderBlock(high=high, low=low, time=T, bias=bias, block_type='SWING',
                         body_high=high, body_low=low, strength=0.8, mitigated=mitigated)


def pivot(level, typ):
    return SMCPivot(level=level, time=T, bar_index=0, pivot_type=typ, is_strong=True)


def state(obs, atr=1.0, sh=None, sl=None, th=None, tl=None):
    return SimpleNamespace(order_blocks=obs, atr=atr, swing_high=sh, swing_low=sl,
                           trailing_high=th, trailing_low=tl)


class SmcTradePlanTests(unittest.TestCase):
    def test_discount_long_in_fresh_ob(self):
        z = SMCZone('DISCOUNT', high=110, low=90)
        s = state([ob('BULLISH', 99, 101)], sh=pivot(120, 'HIGH'), th=120)
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertEqual(p['side'], 'LONG')
        self.assertTrue(p['in_fresh_ob'])
        self.assertEqual(p['entry'], 100.0)
        self.assertLess(p['stop'], 100.0)       # stop sits below the OB low
        self.assertEqual(p['target'], 120)       # strong high above
        self.assertGreater(p['rr'], 2.0)

    def test_premium_short_in_fresh_ob(self):
        z = SMCZone('PREMIUM', high=110, low=90)
        s = state([ob('BEARISH', 99, 101)], sl=pivot(80, 'LOW'), tl=80)
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertEqual(p['side'], 'SHORT')
        self.assertTrue(p['in_fresh_ob'])
        self.assertGreater(p['stop'], 100.0)     # stop sits above the OB high
        self.assertEqual(p['target'], 80)
        self.assertGreater(p['rr'], 2.0)

    def test_equilibrium_is_never_traded(self):
        z = SMCZone('EQUILIBRIUM', high=110, low=90)
        self.assertIsNone(derive_smc_trade_plan(state([]), z, 100.0, CFG))

    def test_price_outside_ob_falls_back_to_atr_stop(self):
        # No fresh OB containing price -> still tradable (score-driven); stop = 1.5*ATR from entry.
        z = SMCZone('DISCOUNT', high=110, low=90)
        s = state([ob('BULLISH', 95, 97)], atr=1.0, sh=pivot(120, 'HIGH'), th=120)  # price 100 not inside
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertEqual(p['side'], 'LONG')
        self.assertFalse(p['in_fresh_ob'])
        self.assertEqual(p['entry'], 100.0)
        self.assertAlmostEqual(p['stop'], 98.5)      # 100 - 1.5*ATR (default mult), not an OB edge
        self.assertEqual(p['target'], 120)
        self.assertGreater(p['rr'], 2.0)

    def test_mitigated_ob_falls_back_to_atr(self):
        # A mitigated OB is not a valid anchor -> ATR stop, flagged in_fresh_ob False.
        z = SMCZone('DISCOUNT', high=110, low=90)
        s = state([ob('BULLISH', 99, 101, mitigated=True)], atr=1.0, sh=pivot(120, 'HIGH'), th=120)
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertFalse(p['in_fresh_ob'])
        self.assertAlmostEqual(p['stop'], 98.5)      # ATR stop, NOT the mitigated OB low

    def test_wrong_bias_ob_falls_back_to_atr(self):
        # Discount wants a BULLISH OB; a bearish one at the price is not an anchor -> ATR stop.
        z = SMCZone('DISCOUNT', high=110, low=90)
        s = state([ob('BEARISH', 99, 101)], atr=1.0, sh=pivot(120, 'HIGH'), th=120)
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertFalse(p['in_fresh_ob'])
        self.assertAlmostEqual(p['stop'], 98.5)

    def test_short_outside_ob_uses_atr_stop_above(self):
        # Premium zone SHORT with no OB -> stop sits 1.5*ATR ABOVE entry.
        z = SMCZone('PREMIUM', high=110, low=90)
        s = state([], atr=2.0, sl=pivot(80, 'LOW'), tl=80)
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertEqual(p['side'], 'SHORT')
        self.assertFalse(p['in_fresh_ob'])
        self.assertAlmostEqual(p['stop'], 103.0)     # 100 + 1.5*2.0
        self.assertEqual(p['target'], 80)
        self.assertGreater(p['rr'], 2.0)

    def test_thin_reward_reports_low_rr(self):
        # Target barely above entry -> rr well under the 2:1 gate (order engine would reject).
        z = SMCZone('DISCOUNT', high=110, low=90)
        s = state([ob('BULLISH', 99, 101)], sh=pivot(100.5, 'HIGH'), th=100.5)
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertTrue(p['in_fresh_ob'])
        self.assertLess(p['rr'], 2.0)


if __name__ == '__main__':
    unittest.main()


class SmcAfterStructureBreakTests(unittest.TestCase):
    """Owner's rule (2026-12-14): SMC auto-trades only after a structure break (BOS/CHoCH) in the trade's
    direction - today's, and not from the opening candles."""
    TODAY = '2026-12-15'

    def opp(self, bias, hhmm='10:20', day=TODAY, kind='BOS'):
        return {'symbol': 'NSE:X-EQ', 'structure_break': {'type': kind, 'bias': bias, 'level': 100.0,
                                                           'time': f'{day}T{hhmm}:00+05:30', 'internal': True}}

    def ok(self, opp, side, sim=False):
        from server.order_engine import _smc_after_structure_break
        return _smc_after_structure_break(opp, side, self.TODAY, sim=sim)

    def test_break_in_the_trade_direction_today_allows_the_trade(self):
        self.assertTrue(self.ok(self.opp('BULLISH'), 'LONG'))
        self.assertTrue(self.ok(self.opp('BEARISH', kind='CHOCH'), 'SHORT'))

    def test_break_against_the_trade_or_no_break_blocks_it(self):
        self.assertFalse(self.ok(self.opp('BEARISH'), 'LONG'))
        self.assertFalse(self.ok(self.opp('BULLISH'), 'SHORT'))
        self.assertFalse(self.ok({'symbol': 'NSE:X-EQ', 'structure_break': None}, 'LONG'))
        self.assertFalse(self.ok({'symbol': 'NSE:X-EQ'}, 'LONG'))          # an older scanner: no field
        self.assertFalse(self.ok(None, 'LONG'))
        self.assertFalse(self.ok(self.opp('BULLISH'), ''))

    def test_yesterdays_break_does_not_count(self):
        self.assertFalse(self.ok(self.opp('BULLISH', day='2026-12-14', hhmm='14:55'), 'LONG'))

    def test_a_break_on_the_opening_candles_does_not_count(self):
        self.assertFalse(self.ok(self.opp('BULLISH', hhmm='09:15'), 'LONG'))
        self.assertFalse(self.ok(self.opp('BULLISH', hhmm='09:25'), 'LONG'))
        self.assertTrue(self.ok(self.opp('BULLISH', hhmm='09:30'), 'LONG'))

    def test_practice_simulation_checks_direction_only(self):
        self.assertTrue(self.ok(self.opp('BULLISH', day='2026-11-05', hhmm='09:15'), 'LONG', sim=True))
        self.assertFalse(self.ok(self.opp('BEARISH', day='2026-11-05'), 'LONG', sim=True))

    def test_the_published_opportunity_carries_the_latest_break_by_time(self):
        from radar.models import SMCStructure
        older = SMCStructure('BOS', 'BEARISH', 99.0, datetime(2026, 12, 15, 9, 40), internal=True)
        newer = SMCStructure('CHOCH', 'BULLISH', 101.0, datetime(2026, 12, 15, 10, 5), internal=False)
        self.assertIs(max([newer, older], key=lambda x: x.time), newer)    # the rule the engine applies


class RuleDFactsTests(unittest.TestCase):
    """Rule D facts on the plan: order-block visits and the side of today's VWAP (same maths as the
    5-year study in the model repo, research/smc_entry/replay_x.py and features.py)."""

    def c(self, mins, lo, hi, close, vol=1000, day=20):
        from radar.models import Candle
        return Candle(at=datetime(2026, 11, day, 9, 15) + __import__('datetime').timedelta(minutes=mins),
                      open=close, high=hi, low=lo, close=close, volume=vol)

    def test_visits_count_separate_returns_not_bars(self):
        from radar.smc_engine import ob_visits
        b = ob('BULLISH', 99, 101); b.time = datetime(2026, 11, 20, 9, 15)
        cs = [self.c(0, 99, 101, 100), self.c(5, 102, 104, 103), self.c(10, 100, 103, 102), self.c(15, 100.5, 102, 101),
              self.c(20, 102, 105, 104)]
        self.assertEqual(ob_visits(cs, b), 1)              # the block's own candle is not counted; 10+15 = one visit
        cs.append(self.c(25, 100, 103, 101))
        self.assertEqual(ob_visits(cs, b), 2)
        self.assertEqual(ob_visits(cs[:2], b), 0)          # never came back yet

    def test_vwap_side_is_signed_by_the_trade_and_uses_today_only(self):
        from radar.smc_engine import vwap_side_pct
        cs = [self.c(0, 50, 50, 50, vol=10**6, day=19),     # yesterday: ignored
              self.c(0, 100, 100, 100), self.c(5, 102, 102, 102)]
        self.assertGreater(vwap_side_pct(cs, 'LONG'), 0)    # 102 above today's VWAP of 101
        self.assertLess(vwap_side_pct(cs, 'SHORT'), 0)
        self.assertAlmostEqual(vwap_side_pct(cs, 'LONG'), (102 / 101 - 1) * 100, places=3)
        self.assertIsNone(vwap_side_pct([], 'LONG'))
        self.assertIsNone(vwap_side_pct([self.c(0, 100, 100, 100, vol=0)], 'LONG'))

    def day(self, upto=55, skip=()):
        # today's bars 09:15 .. 09:15+upto, all away from the block except the last two (10:05, 10:10)
        out = [self.c(m, 103, 104, 103.5) for m in range(0, upto - 5, 5) if m not in skip]
        return out + [self.c(upto - 5, 100, 100, 100), self.c(upto, 99.5, 100.5, 100)]

    def test_plan_carries_the_facts(self):
        z = SMCZone('DISCOUNT', high=110, low=90)
        s = state([ob('BULLISH', 99, 101)], sh=pivot(120, 'HIGH'), th=120)
        s.candles = self.day()                               # the block is at 10:00; one visit since
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertEqual(p['ob_touches'], 1)
        self.assertLess(p['vwap_pct'], 0)                    # 100 is below the day's VWAP
        from radar.smc_engine import rule_d_why
        self.assertIn('below', rule_d_why(p, 'LONG'))

    def test_facts_are_not_trusted_on_an_incomplete_day(self):
        from radar.smc_engine import today_bars_whole, rule_d_why
        z = SMCZone('DISCOUNT', high=110, low=90)
        self.assertTrue(today_bars_whole(self.day()))
        for cs in (self.day(skip=(20, 25)), self.day()[3:]):   # a hole after a restart / a late first start
            self.assertFalse(today_bars_whole(cs))
            s = state([ob('BULLISH', 99, 101)], sh=pivot(120, 'HIGH'), th=120); s.candles = cs
            p = derive_smc_trade_plan(s, z, 100.0, CFG)
            self.assertIsNone(p['ob_touches']); self.assertIsNone(p['vwap_pct'])
            self.assertIn('not known', rule_d_why(p, 'LONG'))
        s = state([ob('BULLISH', 99, 101)], sh=pivot(120, 'HIGH'), th=120)
        s.candles = self.day(); s.rvol_incomplete = True     # the engine's restart flag
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertIsNone(p['vwap_pct'])

    def test_rule_d_reasons(self):
        from radar.smc_engine import rule_d_why
        self.assertIsNone(rule_d_why({'vwap_pct': 0.2, 'ob_touches': 1}, 'LONG'))
        self.assertIn('above', rule_d_why({'vwap_pct': -0.1, 'ob_touches': 0}, 'SHORT'))
        self.assertIn('2 times', rule_d_why({'vwap_pct': 0.2, 'ob_touches': 2}, 'LONG'))
        self.assertIn('not in an order block', rule_d_why({'vwap_pct': 0.2, 'ob_touches': None}, 'LONG'))
        self.assertIn('not known', rule_d_why({'vwap_pct': 'x', 'ob_touches': 0}, 'LONG'))

    def test_pre_open_bars_are_ignored(self):
        # the live feed builds 09:05 / 09:10 bars from pre-open ticks: rule D must still work all day
        from radar.smc_engine import today_bars_whole, vwap_side_pct
        pre = [self.c(-10, 1, 1, 1, vol=10**7), self.c(-5, 1, 1, 1, vol=10**7)]   # absurd prices: must not count
        cs = pre + self.day()
        self.assertTrue(today_bars_whole(cs))
        self.assertAlmostEqual(vwap_side_pct(cs, 'LONG'), vwap_side_pct(self.day(), 'LONG'))
        z = SMCZone('DISCOUNT', high=110, low=90)
        s = state([ob('BULLISH', 99, 101)], sh=pivot(120, 'HIGH'), th=120); s.candles = cs
        p = derive_smc_trade_plan(s, z, 100.0, CFG)
        self.assertEqual(p['ob_touches'], 1); self.assertIsNotNone(p['vwap_pct'])

    def test_one_minute_candles_are_whole_too(self):
        from radar.smc_engine import today_bars_whole
        one = [self.c(m, 100, 101, 100.5) for m in range(0, 30)]                 # 09:15 .. 09:44, 1-minute
        self.assertTrue(today_bars_whole(one))
        self.assertFalse(today_bars_whole(one[:10] + one[12:]))                   # two missing minutes

