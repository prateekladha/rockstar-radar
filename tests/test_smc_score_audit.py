"""SMC scoring audit fixes — A (recency ages against candle time, not wall clock) and B (credit the
best FVG, not the first)."""
import unittest
from datetime import datetime, timedelta

from radar.models import Candle, Instrument, SMCFairValueGap, SMCPivot, SMCSymbolState
from radar.smc_engine import calculate_smc_score
from radar.utils import IST

LAST = datetime(2026, 11, 1, 10, 0, tzinfo=IST)   # a HISTORICAL session (weeks before "now")


def build(fvgs, swing_low_time):
    candles = [Candle(at=LAST - timedelta(minutes=5 * (4 - i)), open=85, high=85.2, low=84.8,
                      close=85, volume=1000) for i in range(5)]   # last candle at LAST
    return SMCSymbolState(
        info=Instrument(symbol='NSE:X-EQ'), candles=candles, atr=1.0,
        swing_high=SMCPivot(120, LAST, 1, 'HIGH', is_strong=True),
        swing_low=SMCPivot(80, swing_low_time, 1, 'LOW', is_strong=True),
        trailing_high=120, trailing_low=80, fair_value_gaps=fvgs, structures=[])


class AuditFixTest(unittest.TestCase):
    def test_B_fvg_credits_best_not_first(self):
        # price 85 sits in both a small non-aligned FVG (listed first) and a large aligned one (second)
        small_bear = SMCFairValueGap(high=86, low=84, time=LAST, bias='BEARISH', gap_size_pct=0.4)
        big_bull = SMCFairValueGap(high=85.5, low=84.5, time=LAST, bias='BULLISH', gap_size_pct=1.5)
        both = build([small_bear, big_bull], LAST)
        only_big = build([big_bull], LAST)
        # best-not-first => ordering can't change the score; the big aligned FVG dominates either way
        self.assertEqual(calculate_smc_score(both, 85), calculate_smc_score(only_big, 85))

    def test_A_recency_uses_candle_time(self):
        # both sessions are historical; a pivot 1h before the last candle must read FRESH vs one 10d old
        fresh = build([], LAST - timedelta(hours=1))
        old = build([], LAST - timedelta(days=10))
        self.assertGreater(calculate_smc_score(fresh, 85), calculate_smc_score(old, 85))


if __name__ == '__main__':
    unittest.main()
