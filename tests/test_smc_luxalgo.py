"""Faithful LuxAlgo SMC detectors — unit tests (pure, deterministic)."""
import unittest
from datetime import datetime, timedelta

from radar.models import Candle
from radar.smc_luxalgo import (
    leg_series, pivots, equal_highs_lows, running_atr, parsed_highs_lows,
    fair_value_gaps, structure_breaks, order_blocks,
)
from radar.utils import IST

T0 = datetime(2026, 11, 30, 9, 15, tzinfo=IST)


def mk(i, high, low, open_=None, close=None, vol=1000):
    o = open_ if open_ is not None else low + (high - low) * 0.3
    c = close if close is not None else low + (high - low) * 0.7
    return Candle(at=T0 + timedelta(minutes=5 * i), open=o, high=high, low=low, close=c, volume=vol)


class PivotTest(unittest.TestCase):
    def test_leg_pivot_high_via_leg_method(self):
        # a clear swing high at index 5 (120), surrounded by lower bars; size=2
        highs = [100, 101, 102, 103, 104, 120, 104, 103, 102, 101, 100]
        lows = [h - 1 for h in highs]
        candles = [mk(i, highs[i], lows[i]) for i in range(len(highs))]
        hi, lo = pivots(candles, size=2)
        self.assertIsNotNone(hi)
        self.assertEqual(hi.level, 120)
        self.assertEqual(hi.bar_index, 5)          # confirmed `size` bars later, recorded at the pivot
        self.assertIsNotNone(lo)

    def test_leg_series_holds_state(self):
        highs = [100, 101, 102, 103, 104, 120, 104, 103, 102, 101, 100]
        lows = [h - 1 for h in highs]
        candles = [mk(i, highs[i], lows[i]) for i in range(len(highs))]
        legs = leg_series(candles, 2)
        self.assertEqual(len(legs), len(candles))
        self.assertIn(legs[-1], (0, 1))


class VolatilityTest(unittest.TestCase):
    def test_parsed_swaps_on_high_vol_bar(self):
        # 20 calm bars, then one huge-range bar -> it should contribute its OPPOSITE extreme
        candles = [mk(i, 100.2, 99.8) for i in range(20)]
        candles.append(mk(20, 130, 70))            # range 60 >> 2*ATR
        pH, pL = parsed_highs_lows(candles)
        self.assertEqual(pH[-1], 70)               # high-vol bar's parsedHigh = its low
        self.assertEqual(pL[-1], 130)              # parsedLow = its high
        self.assertEqual(pH[0], 100.2)             # calm bar unchanged
        self.assertGreater(running_atr(candles)[-1], 0)


class EqualLevelTest(unittest.TestCase):
    def test_equal_highs_detected(self):
        # two swing highs at ~120 within tolerance; size=2
        highs = [100, 101, 120, 101, 100, 99, 100, 120.3, 100, 99, 98]
        lows = [h - 1 for h in highs]
        candles = [mk(i, highs[i], lows[i]) for i in range(len(highs))]
        eqh, eql = equal_highs_lows(candles, size=2, threshold_frac=0.5, atr_val=2.0)
        self.assertTrue(any(abs(lvl - 120.15) < 0.5 for _, lvl in eqh))


class FvgTest(unittest.TestCase):
    def test_bullish_fvg_with_momentum_and_auto_threshold(self):
        candles = [mk(i, 100.2, 99.8, 100, 100) for i in range(3)]       # calm leading bars
        candles += [
            mk(3, 100.0, 99.0, 99.5, 99.6),       # c2
            mk(4, 106.0, 100.0, 100.0, 105.0),    # c1 — strong bullish mover
            mk(5, 107.0, 103.0, 104.0, 106.0),    # c0 — low (103) gaps above c2.high (100)
        ]
        fvgs = fair_value_gaps(candles)
        bull = [g for g in fvgs if g.bias == 'BULLISH']
        self.assertTrue(bull)
        self.assertAlmostEqual(bull[-1].high, 103.0)
        self.assertAlmostEqual(bull[-1].low, 100.0)

    def test_no_fvg_without_gap(self):
        candles = [mk(i, 100 + i * 0.1, 99 + i * 0.1) for i in range(10)]  # smooth, no imbalance
        self.assertEqual(fair_value_gaps(candles), [])


class StructureOrderBlockTest(unittest.TestCase):
    def _series(self):
        highs = [100, 101, 102, 101, 100, 99, 100, 101, 102, 103, 104, 105]
        lows = [h - 1 for h in highs]
        return [mk(i, highs[i], lows[i]) for i in range(len(highs))]

    def test_structure_breaks_are_bos_or_choch(self):
        for b in structure_breaks(self._series(), size=2):
            self.assertIn(b['kind'], ('BOS', 'CHOCH'))
            self.assertIn(b['bias'], ('BULLISH', 'BEARISH'))
            self.assertLess(b['pivot_index'], b['index'])

    def test_order_blocks_well_formed(self):
        obs = order_blocks(self._series(), size=2)
        for ob in obs:
            self.assertLessEqual(ob.low, ob.high)
            self.assertIn(ob.bias, ('BULLISH', 'BEARISH'))


if __name__ == '__main__':
    unittest.main()
