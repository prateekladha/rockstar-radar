"""P2 replay: replaying stored ticks reconstructs engine state through the authoritative ingest path,
and the fidelity diff compares replay vs the live SignalLog."""
import os
import tempfile
import unittest
from datetime import date

from radar.engine import RadarEngine
from radar.models import Instrument, Tick
from radar.replay import fidelity_diff, replay_stream, replay_to_engine
from radar.tickstore import tick_to_json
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


class _StubSMC:
    """Counts the engine calls replay makes, so we can assert SMC sees EVERY tick (not just bar closes)."""
    def __init__(self):
        self.ticks = 0
        self.candles = 0

    def process_tick(self, symbol, t):
        self.ticks += 1

    def process_candle(self, symbol, c):
        self.candles += 1


class ReplayStreamFeedsSmcPerTickTest(unittest.TestCase):
    def test_smc_gets_process_tick_for_every_tick(self):
        # Phase 1 fix: the SMC opportunity is current-price-driven, so replay must feed smc_engine
        # process_tick on EVERY tick (as live does), not only process_candle on bar closes — otherwise
        # replay has the same intrabar blind spot as the OHLC backtest.
        ticks = [_tick('09:15', 1000, 20000), _tick('09:16', 1004, 25000), _tick('09:19', 1002, 40000),
                 _tick('09:20', 1002, 45000), _tick('09:24', 1003, 60000)]
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, 'ticks'), exist_ok=True)
        with open(os.path.join(root, 'ticks', DAY.isoformat() + '.ndjson'), 'w', encoding='utf-8') as f:
            for tk in ticks:
                f.write(tick_to_json(tk) + '\n')
        smc = _StubSMC()
        out = replay_stream(_engine(), smc, root, DAY.isoformat(), interval=5)
        self.assertEqual(smc.ticks, len(ticks))   # one process_tick per tick — the fidelity fix
        self.assertGreaterEqual(smc.candles, 1)    # and process_candle still fires on bar close
        self.assertGreaterEqual(out['bars'], 1)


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
