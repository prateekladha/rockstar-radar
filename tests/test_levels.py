"""Level Engine — pure, deterministic unit tests (no FYERS, no DB)."""
import unittest
from datetime import datetime, timedelta

from radar.models import Candle, SMCOrderBlock, SMCFairValueGap
from radar.levels import (
    SUPPORT, RESISTANCE, Level, ConfluenceZone,
    fib_pivots, emas, volume_profile, eqh_eql, opening_range, mtf_levels, mtf_from_instrument,
    levels_from_order_blocks, levels_from_fvgs, build_zones, net_rr, price_trade,
    score_trade, size_position, build_trade_plan, collect_levels, enabled, _cluster_equal,
)
from radar.models import Instrument
from radar.utils import IST

T0 = datetime(2026, 11, 30, 9, 15, tzinfo=IST)


def c(i, o, h, l, cl, v):
    return Candle(at=T0 + timedelta(minutes=5 * i), open=o, high=h, low=l, close=cl, volume=v)


def flat(n, price, vol=1000):
    """n candles hugging `price`."""
    return [c(i, price, price + 0.1, price - 0.1, price, vol) for i in range(n)]


class FlagTest(unittest.TestCase):
    def test_off_by_default(self):
        self.assertFalse(enabled({}))
        self.assertTrue(enabled({'use_level_engine': True}))


class PivotTest(unittest.TestCase):
    def test_classic_pivots(self):
        lv = {l.meta['name']: round(l.price, 2) for l in fib_pivots(110, 90, 100)}
        self.assertEqual(lv['PP'], 100.0)
        self.assertEqual(lv['R1'], 110.0)
        self.assertEqual(lv['S1'], 90.0)
        self.assertEqual(lv['R2'], 120.0)
        self.assertEqual(lv['S2'], 80.0)
        self.assertEqual(lv['R3'], 130.0)
        self.assertEqual(lv['S3'], 70.0)

    def test_guard(self):
        self.assertEqual(fib_pivots(0, 0, 0), [])
        self.assertEqual(fib_pivots(90, 110, 100), [])  # high<=low


class EmaTest(unittest.TestCase):
    def test_ema_levels_present_and_slope_weighted(self):
        rising = [c(i, 100 + i, 100.5 + i, 99.5 + i, 100 + i, 1000) for i in range(30)]
        levels = {l.kind: l for l in emas(rising)}
        self.assertIn('EMA5', levels)
        self.assertIn('EMA20', levels)
        # steeply rising -> slope modifier shrinks the level weight below the flat base (1.0)
        self.assertLess(levels['EMA5'].weight, 1.0)


class VolumeProfileTest(unittest.TestCase):
    def test_poc_vah_val(self):
        candles = flat(8, 100.0, vol=1000) + [c(8, 95, 96, 95, 95.5, 10), c(9, 104, 105, 104, 104.5, 10)]
        vp = {l.kind: l.price for l in volume_profile(candles)}
        self.assertTrue(99 < vp['POC'] < 101)
        self.assertLess(vp['VAL'], vp['POC'])
        self.assertLess(vp['POC'], vp['VAH'])

    def test_fixed_range_tagged(self):
        candles = flat(10, 100.0)
        lv = volume_profile(candles, fixed_range=(0, 5))
        self.assertTrue(lv and all(l.meta['vp'] == 'fixed_range' for l in lv))


class EqualLevelTest(unittest.TestCase):
    def test_cluster_equal(self):
        got = list(_cluster_equal([105.0, 105.1, 120.0], tol=1.0))
        self.assertEqual(len(got), 1)
        price, n = got[0]
        self.assertAlmostEqual(price, 105.05, places=2)
        self.assertEqual(n, 2)

    def test_no_cluster_when_far(self):
        self.assertEqual(list(_cluster_equal([100.0, 110.0], tol=1.0)), [])


class ZoneTest(unittest.TestCase):
    def test_confluence_beats_lone_level(self):
        levels = [
            Level(100.0, 'PIVOT', SUPPORT, 1.0), Level(100.1, 'OB', SUPPORT, 1.0),
            Level(100.05, 'VAL', SUPPORT, 1.0),            # three stack near 100
            Level(110.0, 'PIVOT', RESISTANCE, 1.0),        # lone at 110
        ]
        zones = build_zones(levels, atr=5.0)                # band = 0.2*5 = 1.0
        strong = max(zones, key=lambda z: z.strength)
        self.assertAlmostEqual(strong.center, 100.05, places=1)
        self.assertEqual(strong.strength, 3.0)
        self.assertEqual(len(strong.members), 3)
        self.assertTrue(any(z.strength == 1.0 for z in zones))  # the lone level stays weak


class RRTest(unittest.TestCase):
    def test_net_rr_matches_engine_formula(self):
        # entry 100, stop 98, target 106, cost 0.15% -> cost 0.15, reward 5.85, risk 2.15
        self.assertAlmostEqual(net_rr(100, 98, 106, 'LONG', 0.15), 5.85 / 2.15, places=4)

    def test_short_side(self):
        self.assertAlmostEqual(net_rr(100, 102, 94, 'SHORT', 0.15), (6 - 0.15) / (2 + 0.15), places=4)


class PriceTradeTest(unittest.TestCase):
    def _zones(self):
        return [
            ConfluenceZone(97.9, 98.1, 98.0, SUPPORT, 3.0, [1, 2, 3]),    # entry (nearest below)
            ConfluenceZone(94.9, 95.1, 95.0, SUPPORT, 2.0, [1, 2]),       # invalidation
            ConfluenceZone(105.9, 106.1, 106.0, RESISTANCE, 2.0, [1, 2]), # target
        ]

    def test_long_entry_anchored_near_cmp(self):
        # nearest support (98) is ~1.9 below CMP, > snap (0.5*atr=1.0) -> entry stays at CMP, NOT
        # dragged to a far zone; stop comes from the nearest support below, target from resistance.
        plan = price_trade('LONG', price=100.0, zones=self._zones(), atr=2.0,
                           config={'min_net_reward_risk': 1.0})
        self.assertIsNotNone(plan)
        self.assertAlmostEqual(plan.entry, 100.0, places=2)         # at CMP (fillable), not a far limit
        self.assertLess(plan.stop, plan.entry)                      # stop strictly below entry
        self.assertGreater(plan.stop, 95.0)                         # from the 98 zone, not miles away
        self.assertAlmostEqual(plan.targets[0], 105.9, places=2)    # confluence target above
        self.assertGreater(plan.rr, 1.0)

    def test_entry_snaps_to_a_very_near_level(self):
        zones = [ConfluenceZone(99.6, 99.7, 99.65, SUPPORT, 3.0, []),   # 0.3 below CMP, within snap
                 ConfluenceZone(94.9, 95.1, 95.0, SUPPORT, 2.0, []),
                 ConfluenceZone(105.9, 106.1, 106.0, RESISTANCE, 2.0, [])]
        plan = price_trade('LONG', 100.0, zones, atr=2.0, config={'min_net_reward_risk': 1.0})
        self.assertAlmostEqual(plan.entry, 99.7, places=1)          # snapped to the near support top

    def test_short_anchored_with_correct_sides(self):
        zones = [ConfluenceZone(101.9, 102.1, 102.0, RESISTANCE, 3.0, []),
                 ConfluenceZone(94.9, 95.1, 95.0, SUPPORT, 2.0, [])]
        plan = price_trade('SHORT', 100.0, zones, atr=2.0, config={'min_net_reward_risk': 1.0})
        self.assertIsNotNone(plan)
        self.assertGreaterEqual(plan.entry, 100.0)                  # at/above CMP
        self.assertGreater(plan.stop, plan.entry)                   # stop above entry for a SHORT
        self.assertLess(plan.targets[0], plan.entry)

    def test_fallback_target_when_no_confluence_ahead(self):
        # only a support, no resistance above -> target is an R:R-multiple fallback, still a valid plan
        # LEGACY switch orb_no_level_no_trade=false only (default: no made-up target - see test_no_target_when_no_level)
        zones = [ConfluenceZone(97.9, 98.1, 98.0, SUPPORT, 2.0, [])]
        plan = price_trade('LONG', 100.0, zones, atr=2.0, config={'min_net_reward_risk': 2.0,
                                                                   'orb_no_level_no_trade': False})
        self.assertIsNotNone(plan)
        self.assertGreaterEqual(plan.rr, 2.0 - 0.01)                # fallback meets the floor
        self.assertGreater(plan.targets[0], plan.entry)

    def test_none_when_atr_unknown(self):
        self.assertIsNone(price_trade('LONG', 100.0, self._zones(), atr=0.0))


class ScoreSizeTest(unittest.TestCase):
    def test_score_in_range_and_monotone(self):
        ez = ConfluenceZone(98, 98, 98, SUPPORT, 5.0, [])
        tz = ConfluenceZone(106, 106, 106, RESISTANCE, 2.0, [])
        from radar.levels import TradePlan
        plan = TradePlan('LONG', 98, 95, [106], 0, 2.5, None, {'entry': ez, 'target': tz})
        lo = score_trade(plan, volume_conviction=0.0, trend_align=-1.0)
        hi = score_trade(plan, volume_conviction=1.0, trend_align=1.0)
        self.assertTrue(0 <= lo <= 100 and 0 <= hi <= 100)
        self.assertGreater(hi, lo)

    def test_size_risk_based(self):
        # 6,00,000 capital, 1% risk, per-share risk 2 -> 3000
        self.assertEqual(size_position(100, 98, 600000, 1.0), 3000)
        self.assertEqual(size_position(100, 98, 600000, 1.0, confidence=0.5), 1500)
        self.assertEqual(size_position(100, 100, 600000, 1.0), 0)   # zero risk -> no size


class AdapterTest(unittest.TestCase):
    def test_order_block_fresh_outweighs_mitigated(self):
        fresh = SMCOrderBlock(high=101, low=99, time=T0, bias='BULLISH', block_type='SWING',
                              body_low=99.5, mitigated=False)
        used = SMCOrderBlock(high=101, low=99, time=T0, bias='BULLISH', block_type='SWING',
                             body_low=99.5, mitigated=True)
        wf = levels_from_order_blocks([fresh])[0].weight
        wu = levels_from_order_blocks([used])[0].weight
        self.assertGreater(wf, wu)
        self.assertEqual(levels_from_order_blocks([fresh])[0].side, SUPPORT)

    def test_filled_fvg_dropped(self):
        filled = SMCFairValueGap(high=101, low=100, time=T0, bias='BULLISH', gap_size_pct=1, filled=True)
        self.assertEqual(levels_from_fvgs([filled]), [])


class EndToEndTest(unittest.TestCase):
    def test_build_trade_plan_long(self):
        # a clean ramp 96 -> 104 (monotone, so no spurious equal-highs), price pulled back to 100,
        # with prior-day pivots + OR + a fresh bull OB stacking support below and resistance above.
        candles = [c(i, 96 + i * 0.42, 96 + i * 0.42 + 0.3, 96 + i * 0.42 - 0.3, 96 + i * 0.42, 1000)
                   for i in range(20)]
        obs = [SMCOrderBlock(high=98.2, low=97.8, time=T0, bias='BULLISH', block_type='SWING',
                             body_low=98.0, mitigated=False)]
        plan = build_trade_plan(
            direction='LONG', price=100.0, candles=candles, capital=600000, risk_pct=1.0,
            config={'min_net_reward_risk': 1.0, 'use_level_engine': True},
            prev_day={'high': 106, 'low': 94, 'close': 100},
            or_high=104.0, or_low=96.0, order_blocks=obs,
            volume_conviction=0.6, trend_align=0.5,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan.direction, 'LONG')
        self.assertGreater(plan.qty, 0)
        self.assertTrue(0 <= plan.score <= 100)
        self.assertLess(plan.stop, plan.entry)
        self.assertGreater(plan.targets[0], plan.entry)

    def test_collect_levels_includes_all_producers(self):
        candles = [c(i, 100 + (i % 3), 100.5 + (i % 3), 99.5 + (i % 3), 100 + (i % 3), 1000)
                   for i in range(30)]
        levels = collect_levels(
            candles=candles, prev_day={'high': 106, 'low': 94, 'close': 100},
            or_high=103, or_low=97, mtf={'day_high': 108, 'day_low': 92},
            order_blocks=[SMCOrderBlock(100, 99, T0, 'BULLISH', 'SWING', body_low=99.5)],
            fvgs=[SMCFairValueGap(101, 100, T0, 'BULLISH', 1.0)],
        )
        kinds = {l.kind for l in levels}
        for k in ('PIVOT', 'EMA5', 'EMA20', 'POC', 'OR', 'MTF', 'OB', 'FVG'):
            self.assertIn(k, kinds)


class MtfTest(unittest.TestCase):
    def test_mtf_from_instrument(self):
        info = Instrument(symbol='X', previous_high=106, previous_low=94,
                          previous_week_high=110, previous_week_low=90,
                          previous_month_high=120, previous_month_low=80)
        mtf = mtf_from_instrument(info)
        self.assertEqual(mtf, {'day_high': 106, 'day_low': 94, 'week_high': 110,
                               'week_low': 90, 'month_high': 120, 'month_low': 80})
        self.assertNotIn('week_high', mtf_from_instrument(Instrument(symbol='Y')))  # zeros dropped


if __name__ == '__main__':
    unittest.main()
