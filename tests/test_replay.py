"""P2 replay: replaying stored ticks reconstructs engine state through the authoritative ingest path,
and the fidelity diff compares replay vs the live SignalLog."""
import unittest
from datetime import date

from radar.engine import RadarEngine
from radar.models import Instrument, Tick
from radar.replay import fidelity_diff, replay_to_engine
from radar.utils import IST, load_config, market_dt

CFG = dict(load_config(), use_one_minute_candles=False, rvol_mode='per_bar')
DAY = date(2026, 11, 4)
SYM = 'NSE:TEST-EQ'


def _engine():
    inst = Instrument(SYM, 'Test', 120, 1.8, 1000, [1016, 1035], [975, 990])
    e = RadarEngine([inst], CFG, DAY, mode='SIMULATION')
    e.set_baseline(SYM, {'09:15': 10000, '09:20': 10000, '09:25': 10000, '09:30': 10000, '09:35': 10000})
    return e


def _tick(t, price, vol):
    return Tick(symbol=SYM, price=price, time=market_dt(DAY, t), daily_volume=vol)


class ReplayDrivesEngineTest(unittest.TestCase):
    def test_replay_reconstructs_opening_range(self):
        # Ticks across the 09:15 and 09:20 buckets → replay derives two 5-min bars and feeds them via
        # ingest_closed_bar, so the opening range (09:15 bar, observed at its 09:20 close) is set.
        ticks = {SYM: [
            _tick('09:15', 1000, 20000), _tick('09:16', 1004, 25000), _tick('09:19', 1002, 40000),
            _tick('09:20', 1002, 45000), _tick('09:24', 1003, 60000),
        ]}
        e = _engine()
        out = replay_to_engine(e, None, ticks, interval=5)
        self.assertEqual(out['bars'], 2)
        op = e.states[SYM].opening
        self.assertIsNotNone(op)                              # replay rebuilt the opening range
        self.assertEqual((op.high, op.low), (1004, 1000))

    def test_replay_is_deterministic(self):
        ticks = {SYM: [_tick('09:15', 1000, 20000), _tick('09:19', 1002, 40000),
                       _tick('09:20', 1002, 45000), _tick('09:24', 1003, 60000)]}
        a = replay_to_engine(_engine(), None, ticks, interval=5)
        b = replay_to_engine(_engine(), None, ticks, interval=5)
        self.assertEqual(a['best_state'], b['best_state'])    # same ticks → same state, every time


class FidelityDiffTest(unittest.TestCase):
    def test_clean_match(self):
        r = fidelity_diff({'A': 'CONFIRMED', 'B': 'RETEST_READY'},
                          {'A': 'CONFIRMED', 'B': 'RETEST_READY'})
        self.assertTrue(r['clean'])
        self.assertEqual(r['match_ratio'], 1.0)
        self.assertEqual(r['matched'], 2)

    def test_mismatch_is_flagged(self):
        r = fidelity_diff({'A': 'CONFIRMED'}, {'A': 'RETEST_READY'})
        self.assertFalse(r['clean'])
        self.assertEqual(r['mismatched'], [{'symbol': 'A', 'replay': 'CONFIRMED', 'live': 'RETEST_READY'}])

    def test_only_one_side_is_flagged(self):
        r = fidelity_diff({'A': 'CONFIRMED', 'C': 'READY'}, {'A': 'CONFIRMED', 'D': 'CONFIRMED'})
        self.assertFalse(r['clean'])
        self.assertEqual(r['only_replay'], [{'symbol': 'C', 'replay': 'READY'}])
        self.assertEqual(r['only_live'], [{'symbol': 'D', 'live': 'CONFIRMED'}])


if __name__ == '__main__':
    unittest.main()
