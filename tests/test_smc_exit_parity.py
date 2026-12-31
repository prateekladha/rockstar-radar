"""SMC exits: practice simulation and the backtest follow production's moving target, and the research
stop-follow rules only ever tighten a stop."""
import json
import os
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))

import backtest as bt                                        # noqa: E402
from radar.utils import IST                                  # noqa: E402
from server import order_engine as oe                        # noqa: E402
from server.db import Base                                   # noqa: E402
from server.models import SimOrder, SimRun                   # noqa: E402
from server.sim_controller import SimulationController       # noqa: E402

SYM = 'NSE:AAA-EQ'
TODAY = '2026-12-10'


def opp(side='LONG', entry=100.0, stop=98.0, target=106.0, rr=2.9, score=90, bias=None, **kw):
    bias = bias or ('BULLISH' if side == 'LONG' else 'BEARISH')
    return {'symbol': SYM, 'score': score, 'zone': 'DISCOUNT',
            'trade': {'side': side, 'entry': entry, 'stop': stop, 'target': target, 'rr': rr,
                      'vwap_pct': 0.3, 'ob_touches': 0},       # passes rule D
            'structure_break': {'type': 'BOS', 'bias': bias, 'time': f'{TODAY}T09:45:00+05:30'},
            'strong_high': None, 'weak_high': None, 'strong_low': None, 'weak_low': None, **kw}


class SimMovingTargetTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, future=True)()

    def ctl(self, **cfg):
        run = SimRun(user_id=1, name='t', start_date=TODAY, start_time='09:15', end_date=TODAY, end_time='15:30',
                     bar_interval='5', config=json.dumps({'strategy': 'SMC', 'auto_paper_trade': 1,
                                                          'capital_inr': 1000000, 'risk_pct': 1.0, **cfg}))
        self.db.add(run); self.db.commit()
        c = SimulationController(self.db, run)
        c.current_time = datetime.fromisoformat(f'{TODAY}T10:30:00').replace(tzinfo=IST)
        return c

    def test_a_let_run_position_gets_production_s_moving_target_on_the_next_bar(self):
        c = self.ctl(smc_runner_target=1, smc_dynamic_target=1)     # the flag is off by default since 2026-12-15
        c._execute_auto_trades_smc([opp()])
        order = c.open_orders[SYM]
        self.assertIsNone(order.target)                              # opened with no target, as live
        c._retarget_open_smc([opp(target=107.5)])
        self.assertEqual(order.target, 107.5)
        # the very rule production applies
        self.assertEqual(order.target, oe._floor_dyn_target(100.0, 98.0, 'LONG',
                                                            oe._smc_dyn_target(opp(target=107.5), 'LONG', 100.0), 1.0))
        c._retarget_open_smc([opp(target=101.0)])                    # nearer than 1R: floored at entry + 1R
        self.assertEqual(order.target, 102.0)
        c._retarget_open_smc([])                                     # the stock left the radar: target stays
        self.assertEqual(order.target, 102.0)

    def test_off_the_radar_from_the_start_it_rides_and_the_flag_off_changes_nothing(self):
        c = self.ctl(smc_runner_target=1, smc_dynamic_target=1)
        c._execute_auto_trades_smc([opp()])
        c._retarget_open_smc([])
        self.assertIsNone(c.open_orders[SYM].target)
        c2 = self.ctl(smc_runner_target=1, smc_dynamic_target=0)
        c2._execute_auto_trades_smc([opp()])
        c2._retarget_open_smc([opp(target=107.5)])
        self.assertIsNone(c2.open_orders[SYM].target)

    def test_falls_back_to_the_nearest_swing_and_never_aims_behind_the_entry(self):
        c = self.ctl(smc_runner_target=1, smc_dynamic_target=1)     # the flag is off by default since 2026-12-15
        c._execute_auto_trades_smc([opp()])
        order = c.open_orders[SYM]
        o = opp(strong_high=109.0, weak_high=104.0); o['trade'] = None
        c._retarget_open_smc([o])
        self.assertEqual(order.target, 104.0)

    def test_the_page_s_reward_to_risk_field_applies_to_smc(self):
        thin = opp(rr=1.5)
        c = self.ctl()                                               # product default: SMC needs 2.0
        c._execute_auto_trades_smc([thin])
        self.assertNotIn(SYM, c.open_orders)
        c = self.ctl(min_net_reward_risk=1.0)                        # the Simulation page's field
        c._execute_auto_trades_smc([thin])
        self.assertIn(SYM, c.open_orders)
        c = self.ctl(min_net_reward_risk=1.0, smc_min_net_reward_risk=2.0)   # the SMC key wins when named
        c._execute_auto_trades_smc([thin])
        self.assertNotIn(SYM, c.open_orders)


class BacktestMovingTargetTest(unittest.TestCase):
    def o(self, target=None, **kw):
        base = dict(trade={'target': target} if target else None, strong_high=None, weak_high=None,
                    strong_low=None, weak_low=None)
        return SimpleNamespace(**{**base, **kw})

    def test_same_answers_as_production(self):
        cases = [('LONG', 100.0, 98.0, {'trade': {'target': 107.5}}), ('LONG', 100.0, 98.0, {'trade': {'target': 101.0}}),
                 ('LONG', 100.0, 98.0, {'trade': {'target': 95.0}}),       # the stock's plan has flipped SHORT
                 ('SHORT', 100.0, 102.0, {'trade': {'target': 93.0}}), ('SHORT', 100.0, 102.0, {'trade': {'target': 99.5}}),
                 ('LONG', 100.0, 98.0, {'trade': None, 'strong_high': 109.0, 'weak_high': 104.0}),
                 ('SHORT', 100.0, 102.0, {'trade': None, 'strong_low': 91.0, 'weak_low': 96.0}),
                 ('LONG', 100.0, 98.0, {'trade': None})]
        for side, entry, stop, d in cases:
            full = {'trade': None, 'strong_high': None, 'weak_high': None, 'strong_low': None, 'weak_low': None, **d}
            nt = oe._smc_dyn_target(full, side, entry)
            if nt:
                nt = oe._floor_dyn_target(entry, stop, side, nt, 1.0)
            want = nt if nt and ((side == 'LONG' and nt > entry) or (side == 'SHORT' and nt < entry)) else None
            self.assertEqual(bt.live_dyn_target(SimpleNamespace(**full), side, entry, stop, 1.0), want, (side, d))
        self.assertIsNone(bt.live_dyn_target(None, 'LONG', 100.0, 98.0, 1.0))


class FollowStopTest(unittest.TestCase):
    def test_swing_stop_sits_behind_the_swing_but_not_inside_the_noise(self):
        # LONG from 100 (stop 98), price now 104, latest swing low 102.5: stop goes just under it
        s = bt.follow_stop('swing', 'LONG', 100.0, 98.0, 98.0, 104.0, swing=102.5, atr=1.0, noise_pct=0.5)
        self.assertAlmostEqual(s, 102.4)
        # swing right under the price: kept a noise floor away from the price instead
        s = bt.follow_stop('swing', 'LONG', 100.0, 98.0, 98.0, 104.0, swing=103.9, atr=1.0, noise_pct=1.0)
        self.assertAlmostEqual(s, 104.0 - 1.04)
        # mirrored for a SHORT
        s = bt.follow_stop('swing', 'SHORT', 100.0, 102.0, 102.0, 96.0, swing=97.5, atr=1.0, noise_pct=0.5)
        self.assertAlmostEqual(s, 97.6)

    def test_a_stop_is_never_loosened_and_never_put_beyond_the_price(self):
        self.assertIsNone(bt.follow_stop('swing', 'LONG', 100.0, 98.0, 103.0, 104.0, swing=102.5, atr=1.0))
        self.assertIsNone(bt.follow_stop('swing', 'LONG', 100.0, 98.0, 98.0, 99.0, swing=97.0, atr=1.0))   # looser
        self.assertIsNone(bt.follow_stop('swing', 'LONG', 100.0, 98.0, 98.0, 104.0, swing=105.0))          # above price
        self.assertIsNone(bt.follow_stop('swing', 'LONG', 100.0, 98.0, 98.0, 104.0, swing=None))

    def test_breakeven_and_trail(self):
        self.assertIsNone(bt.follow_stop('breakeven', 'LONG', 100.0, 98.0, 98.0, 101.0, best=101.9))
        self.assertEqual(bt.follow_stop('breakeven', 'LONG', 100.0, 98.0, 98.0, 101.0, best=102.0), 100.0)
        self.assertIsNone(bt.follow_stop('breakeven', 'LONG', 100.0, 98.0, 98.0, 99.5, best=102.0))   # price below entry
        self.assertEqual(bt.follow_stop('breakeven', 'SHORT', 100.0, 102.0, 102.0, 99.0, best=98.0), 100.0)
        # target pushed out 106 -> 108 with price at 105: stop to 103
        self.assertEqual(bt.follow_stop('trail', 'LONG', 100.0, 98.0, 98.0, 105.0, old_target=106.0, new_target=108.0), 103.0)
        self.assertIsNone(bt.follow_stop('trail', 'LONG', 100.0, 98.0, 98.0, 105.0, old_target=108.0, new_target=106.0))
        # the first target given to a let-run position is not an extension
        self.assertIsNone(bt.follow_stop('trail', 'LONG', 100.0, 98.0, 98.0, 105.0, old_target=100000.0, new_target=108.0))
        self.assertIsNone(bt.follow_stop('trail', 'SHORT', 100.0, 102.0, 102.0, 95.0, old_target=0.0, new_target=92.0))


class BacktestOptionsSmoke(unittest.TestCase):
    def test_every_exit_variant_runs(self):
        from test_backtest import _series
        from radar.models import Candle
        hist = {SYM: [Candle(at=datetime.fromisoformat(c['at']), open=c['open'], high=c['high'], low=c['low'],
                             close=c['close'], volume=c['volume']) for c in _series(400)]}
        cfg = {'max_trades_per_symbol': 4, 'exit_velocity_governor': False}
        for ds in ('off', 'swing', 'major', 'breakeven', 'trail'):
            tr = bt.run(hist, cfg, min_score=35, max_risk=6000, min_rr=0.0, structure_break=False, runner=True,
                        dynamic_target='live', full_ticks=True, block_after_stop=True, dynamic_stop=ds)
            self.assertIsInstance(tr, list)

    def test_the_live_target_rule_is_the_only_one_that_moves_the_target(self):
        # the older research rule (nearest volume-profile level) must not also run in 'live' mode
        from unittest.mock import patch
        from test_backtest import _series
        from radar.models import Candle
        hist = {SYM: [Candle(at=datetime.fromisoformat(c['at']), open=c['open'], high=c['high'], low=c['low'],
                             close=c['close'], volume=c['volume']) for c in _series(400)]}
        with patch.object(bt, 'nearest_target', side_effect=AssertionError('old target rule ran')), \
                patch.object(bt, 'live_dyn_target', wraps=bt.live_dyn_target) as live:
            tr = bt.run(hist, {'max_trades_per_symbol': 4}, min_score=35, max_risk=6000, min_rr=0.0,
                        structure_break=False, runner=True, dynamic_target='live', full_ticks=True)
        if tr:
            self.assertTrue(live.called)


if __name__ == '__main__':
    unittest.main()


class SimRuleDTest(unittest.TestCase):
    """The practice simulation applies rule D exactly as paper and live do."""
    setUp = SimMovingTargetTest.setUp
    ctl = SimMovingTargetTest.ctl

    def test_rule_d_skips_in_the_simulation_too(self):
        c = self.ctl(smc_rule_d=1)
        bad = opp(); bad['trade'].update(vwap_pct=-0.3, ob_touches=0)
        c._execute_auto_trades_smc([bad])
        self.assertNotIn(SYM, c.open_orders)
        good = opp(); good['trade'].update(vwap_pct=0.3, ob_touches=1)
        c._execute_auto_trades_smc([good])
        self.assertIn(SYM, c.open_orders)
