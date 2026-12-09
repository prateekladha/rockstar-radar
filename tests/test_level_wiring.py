"""Level Engine wiring into the SMC trade-plan path — gated by `use_level_engine` (default OFF)."""
import unittest
from datetime import datetime, timedelta

from radar.models import Candle, Instrument, SMCOrderBlock, SMCPivot, SMCSymbolState, SMCZone
from radar.smc_engine import derive_smc_trade_plan
from radar.utils import IST

T0 = datetime(2026, 11, 30, 9, 15, tzinfo=IST)


def _ramp():
    # clean ramp 96 -> 104, monotone (no spurious equal-highs)
    return [Candle(at=T0 + timedelta(minutes=5 * i), open=96 + i * 0.42, high=96 + i * 0.42 + 0.3,
                   low=96 + i * 0.42 - 0.3, close=96 + i * 0.42, volume=1000) for i in range(20)]


def _state(candles):
    info = Instrument(symbol='NSE:TCS-EQ', resistance=[106.0], support=[94.0],
                      daily_atr_pct=1.5, previous_close=100.0)
    return SMCSymbolState(
        info=info, candles=candles, atr=1.0,
        order_blocks=[SMCOrderBlock(high=98.2, low=97.8, time=T0, bias='BULLISH',
                                    block_type='SWING', body_low=98.0, mitigated=False)],
        swing_high=SMCPivot(level=106.0, time=T0, bar_index=1, pivot_type='HIGH'),
        trailing_high=106.0, trailing_low=94.0)


DISCOUNT = SMCZone(zone_type='DISCOUNT', high=99.0, low=95.0)


class SmcWiringTest(unittest.TestCase):
    def test_flag_off_is_unchanged(self):
        plan = derive_smc_trade_plan(_state(_ramp()), DISCOUNT, 100.0, {})
        # legacy behaviour: SMC enters at market (current_price)
        self.assertEqual(plan['entry'], 100.0)

    def test_smc_trades_on_fresh_ob_tap(self):
        # New logic: price INSIDE a fresh bullish OB (97.8–98.2) -> a real trigger -> tradeable ticket
        # with entry at the OB, stop just below it, target on liquidity/swing. (strong-level filter off
        # here — it's exercised in StrongLevelFilterTest below.)
        cfg = {'use_level_engine': True, 'min_net_reward_risk': 1.0}
        plan = derive_smc_trade_plan(_state(_ramp()), DISCOUNT, 98.0, cfg)
        self.assertIn('entry', plan)
        self.assertIs(plan.get('confluence'), True)           # real OB tap -> auto-tradeable
        self.assertTrue(plan['in_fresh_ob'])
        self.assertLess(plan['stop'], plan['entry'])          # stop just below the OB
        self.assertGreater(plan['target'], plan['entry'])     # target above (liquidity/swing)

    def test_smc_no_ob_tap_no_trade(self):
        # Price NOT in any fresh OB (100 vs OB 97.8–98.2) -> no trigger -> watch item, NOT auto-traded.
        cfg = {'use_level_engine': True, 'min_net_reward_risk': 1.0}
        plan = derive_smc_trade_plan(_state(_ramp()), DISCOUNT, 100.0, cfg)
        self.assertNotIn('entry', plan)        # no OB tap -> no ticket
        self.assertFalse(plan['in_fresh_ob'])
        self.assertIs(plan.get('confluence'), False)
        self.assertEqual(plan['side'], 'LONG')


def _state_with_low(is_strong):
    s = _state(_ramp())
    s.swing_low = SMCPivot(level=95.0, time=T0, bar_index=2, pivot_type='LOW', is_strong=is_strong)
    return s

if __name__ == '__main__':
    unittest.main()
