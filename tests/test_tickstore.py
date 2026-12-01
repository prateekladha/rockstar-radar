"""P1 tick store: append-only capture, object-store roll-up, multi-resolution derivation, read-through
history cache, and gap/completeness — all deterministic and DB-free."""
import tempfile
import unittest
from datetime import datetime

from radar.models import Candle, Tick
from radar.tickstore import (BarStore, Completeness, HistoryProvider, LocalObjectStore, TickLog,
                             completeness, derive_bars, expected_bar_starts, json_to_tick, read_ticks,
                             tick_to_json)
from radar.utils import IST

DAY = '2026-11-30'


def _t(hh, mm, ss, price, vol, sym='NSE:TCS-EQ'):
    return Tick(symbol=sym, price=price, time=datetime(2026, 11, 30, hh, mm, ss, tzinfo=IST),
                daily_volume=vol)


class SerializationTest(unittest.TestCase):
    def test_round_trip(self):
        t = _t(9, 15, 3, 101.5, 1234)
        back = json_to_tick(tick_to_json(t))
        self.assertEqual((back.symbol, back.price, back.daily_volume), (t.symbol, t.price, t.daily_volume))
        self.assertEqual(int(back.time.timestamp()), int(t.time.timestamp()))


class TickLogTest(unittest.TestCase):
    def test_capture_and_read_back(self):
        with tempfile.TemporaryDirectory() as d:
            log = TickLog(d)
            ticks = [_t(9, 15, i, 100 + i, 10 * (i + 1)) for i in range(50)]
            for t in ticks:
                log.append(t)
            log.close()
            got = list(read_ticks(d, DAY))
            self.assertEqual(len(got), 50)
            self.assertEqual([g.price for g in got], [t.price for t in ticks])

    def test_never_loses_silently(self):
        # Invariant: every appended tick is either written or counted as dropped — never vanishes.
        with tempfile.TemporaryDirectory() as d:
            log = TickLog(d, max_queue=4)
            n = 2000
            for i in range(n):
                log.append(_t(9, 15, i % 60, 100 + (i % 10), i + 1))
            log.close()
            self.assertEqual(log.written + log.dropped, n)

    def test_roll_up_to_object_store_and_read(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as o:
            log = TickLog(d)
            for i in range(10):
                log.append(_t(9, 16, i, 200 + i, 5 * (i + 1)))
            log.close()
            store = LocalObjectStore(o)
            n = log.roll_up(DAY, store)
            self.assertGreater(n, 0)
            self.assertIn(f'ticks/{DAY}.ndjson', store.list('ticks'))
            # read back purely from the object store (no local file)
            with tempfile.TemporaryDirectory() as empty:
                got = list(read_ticks(empty, DAY, store=store))
            self.assertEqual(len(got), 10)

    def test_symbol_filter(self):
        with tempfile.TemporaryDirectory() as d:
            log = TickLog(d)
            log.append(_t(9, 15, 1, 100, 10, sym='NSE:TCS-EQ'))
            log.append(_t(9, 15, 2, 500, 20, sym='NSE:INFY-EQ'))
            log.close()
            got = list(read_ticks(d, DAY, symbol='NSE:INFY-EQ'))
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0].symbol, 'NSE:INFY-EQ')


class DeriveBarsTest(unittest.TestCase):
    def test_five_minute_ohlcv_and_volume_delta(self):
        ticks = [_t(9, 15, 0, 100, 10), _t(9, 16, 0, 102, 40), _t(9, 19, 0, 101, 100),  # bucket 09:15
                 _t(9, 20, 0, 101, 150), _t(9, 24, 0, 105, 250)]                         # bucket 09:20
        bars = derive_bars(ticks, 5)
        self.assertEqual(len(bars), 2)
        b1, b2 = bars
        self.assertEqual((b1.open, b1.high, b1.low, b1.close), (100, 102, 100, 101))
        self.assertEqual(b1.volume, 90)                 # first bar: 100 - first-tick 10
        self.assertEqual((b2.open, b2.high, b2.low, b2.close), (101, 105, 101, 105))
        self.assertEqual(b2.volume, 150)                # 250 - prior cum 100

    def test_one_minute_resolution_splits_finer(self):
        ticks = [_t(9, 15, 0, 100, 10), _t(9, 16, 0, 101, 20), _t(9, 17, 0, 102, 30)]
        self.assertEqual(len(derive_bars(ticks, 1)), 3)   # three 1-min bars
        self.assertEqual(len(derive_bars(ticks, 5)), 1)   # one 5-min bar


class CompletenessTest(unittest.TestCase):
    def test_full_grid_is_complete(self):
        exp = expected_bar_starts(DAY, 5)
        self.assertEqual(len(exp), 75)                    # 09:15–15:30 = 375 min / 5
        bars = [Candle(at=ts, open=1, high=1, low=1, close=1, volume=1) for ts in exp]
        c = completeness(bars, DAY, 5)
        self.assertTrue(c.complete)
        self.assertEqual(c.ratio, 1.0)

    def test_gap_is_detected(self):
        exp = expected_bar_starts(DAY, 5)
        bars = [Candle(at=ts, open=1, high=1, low=1, close=1, volume=1) for ts in exp[:-3]]  # drop 3
        c = completeness(bars, DAY, 5)
        self.assertFalse(c.complete)
        self.assertEqual(len(c.missing), 3)
        self.assertEqual(c.present, 72)


class HistoryCacheTest(unittest.TestCase):
    def test_read_through_fetches_once_then_caches(self):
        with tempfile.TemporaryDirectory() as o:
            calls = {'n': 0}

            def fetch(symbol, interval, day):
                calls['n'] += 1
                return [Candle(at=datetime(2026, 11, 28, 9, 15, tzinfo=IST), open=1, high=2, low=1,
                               close=2, volume=5)]

            hp = HistoryProvider(BarStore(LocalObjectStore(o)), fetch)
            a = hp.history('NSE:TCS-EQ', 5, '2026-11-28')
            b = hp.history('NSE:TCS-EQ', 5, '2026-11-28')   # served from cache
            self.assertEqual(len(a), 1)
            self.assertEqual([c.close for c in b], [c.close for c in a])
            self.assertEqual(calls['n'], 1)                 # FYERS hit exactly once
            self.assertEqual((hp.hits, hp.misses), (1, 1))


if __name__ == '__main__':
    unittest.main()
