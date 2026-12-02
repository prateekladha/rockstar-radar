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

    def test_flag_on_overrides_with_confluence(self):
        cfg = {'use_level_engine': True, 'min_net_reward_risk': 1.0}
        plan = derive_smc_trade_plan(_state(_ramp()), DISCOUNT, 100.0, cfg)
        self.assertIn('entry', plan)
        self.assertLess(plan['stop'], plan['entry'])          # LONG: stop below entry
        self.assertGreater(plan['target'], plan['entry'])     # target above entry
        self.assertGreater(plan['rr'], 0)
        # the engine re-priced away from a naive market entry to a confluence level
        self.assertNotEqual(plan['entry'], 100.0)

    def test_smc_is_authoritative_no_confluence_no_trade(self):
        # SMC is authoritative under the Level Engine: no candles + no resistance above -> no confluence
        # plan -> the setup is dropped to untradeable (no naked fade).
        info = Instrument(symbol='NSE:X-EQ', resistance=[], support=[94.0],
                          daily_atr_pct=1.5, previous_close=100.0)
        state = SMCSymbolState(
            info=info, candles=[], atr=1.0,
            order_blocks=[SMCOrderBlock(high=98.2, low=97.8, time=T0, bias='BULLISH',
                                        block_type='SWING', body_low=98.0, mitigated=False)],
            swing_high=SMCPivot(level=106.0, time=T0, bar_index=1, pivot_type='HIGH'),
            trailing_high=106.0, trailing_low=94.0)
        cfg = {'use_level_engine': True, 'min_net_reward_risk': 1.0}
        plan = derive_smc_trade_plan(state, DISCOUNT, 100.0, cfg)
        self.assertNotIn('entry', plan)        # untradeable when no confluence plan
        self.assertEqual(plan['side'], 'LONG')


if __name__ == '__main__':
    unittest.main()
