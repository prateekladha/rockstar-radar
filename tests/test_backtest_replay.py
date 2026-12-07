"""Tick-replay backtest capture hook (tools/backtest_replay) — entry off live engine state, exit at the
real tick price, sizing + re-entry cap, for both ORB and SMC."""
import os
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))
from backtest_replay import _capture_hook  # noqa: E402

CFG = {'new_signals_stop': '15:00', 'max_trades_per_symbol': 2, 'min_net_reward_risk': 2.0}


def _at(h, m):
    return datetime(2026, 12, 7, h, m)


def _hook(engine, smc, trades, positions, counts):
    return _capture_hook(engine, smc, CFG, 1000.0, trades, positions, counts, {})


def _orb_engine(**st):
    base = dict(state='RETEST_READY', side='LONG', entry=100.0, stop=98.0, target=104.0, net_rr=2.0)
    base.update(st)
    return SimpleNamespace(states={'X': SimpleNamespace(**base)})


class CaptureHookTest(unittest.TestCase):
    def test_orb_entry_then_target_exit(self):
        trades, positions, counts = [], {}, {}
        hook = _hook(_orb_engine(), None, trades, positions, counts)
        hook('X', 100.0, _at(10, 0))                       # RETEST_READY -> open; qty = floor(1000/2) = 500
        self.assertEqual(positions['X']['qty'], 500)
        self.assertEqual(positions['X']['strat'], 'ORB')
        hook('X', 104.0, _at(10, 30))                      # tick hits target -> close
        self.assertFalse(positions)
        self.assertEqual(len(trades), 1)
        self.assertEqual((trades[0]['reason'], trades[0]['pnl']), ('target', 2000.0))

    def test_stop_exit_is_negative(self):
        trades, positions, counts = [], {}, {}
        hook = _hook(_orb_engine(), None, trades, positions, counts)
        hook('X', 100.0, _at(10, 0))
        hook('X', 98.0, _at(10, 5))                        # tick hits stop
        self.assertEqual((trades[0]['reason'], trades[0]['pnl']), ('stop', -1000.0))

    def test_no_entry_when_rr_below_floor(self):
        trades, positions, counts = [], {}, {}
        hook = _hook(_orb_engine(net_rr=1.0), None, trades, positions, counts)   # 1.0 < 2.0 floor
        hook('X', 100.0, _at(10, 0))
        self.assertFalse(positions)

    def test_no_entry_after_cutoff(self):
        trades, positions, counts = [], {}, {}
        hook = _hook(_orb_engine(), None, trades, positions, counts)
        hook('X', 100.0, _at(15, 1))                       # past new_signals_stop
        self.assertFalse(positions)

    def test_reentry_capped(self):
        trades, positions, counts = [], {}, {}
        eng = _orb_engine()
        hook = _hook(eng, None, trades, positions, counts)
        for _ in range(3):                                 # three round-trips, cap is 2
            hook('X', 100.0, _at(10, 0))
            hook('X', 104.0, _at(10, 5))
        self.assertEqual(len(trades), 2)                   # third entry blocked by max_trades_per_symbol

    def test_smc_opportunity_entry(self):
        trades, positions, counts = [], {}, {}
        plan = {'side': 'SHORT', 'entry': 200.0, 'stop': 202.0, 'target': 196.0, 'rr': 2.0, 'confluence': True}
        smc = SimpleNamespace(states={'X': SimpleNamespace(opportunity=SimpleNamespace(trade=plan))})
        engine = SimpleNamespace(states={})                # no ORB signal
        hook = _hook(engine, smc, trades, positions, counts)
        hook('X', 200.0, _at(10, 0))
        self.assertEqual(positions['X']['strat'], 'SMC')
        hook('X', 196.0, _at(10, 20))                      # SHORT target
        self.assertEqual((trades[0]['side'], trades[0]['reason'], trades[0]['pnl']), ('SHORT', 'target', 2000.0))


if __name__ == '__main__':
    unittest.main()
