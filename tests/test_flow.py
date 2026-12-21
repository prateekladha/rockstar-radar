"""The order-flow recorder: right numbers, its own file, and never in the way of the live feed."""
import gzip
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from radar.flow import FlowRecorder
from radar.models import Tick
from radar.tickstore import LocalObjectStore, json_to_tick, tick_to_json
from radar.utils import IST

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=IST)

CLOCK = lambda: (T0 + timedelta(days=2)).timestamp()


def tk(sec, price, vol, bid=99.9, ask=100.1, bs=300, as_=100, tb=6000, ts=2000, sym='NSE:X-EQ', day=0):
    return Tick(sym, price, T0 + timedelta(days=day, seconds=sec), vol, 100.0, bid, ask, bs, as_, tb, ts)


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.f = FlowRecorder(self.tmp.name, 'u1', clock=CLOCK)
        self.addCleanup(self.f.close)

    def rows(self, day='2026-12-22', ticks=()):
        for t in ticks:
            self.f.append(t)
        self.f.flush(final=True)
        p = self.f.path_for(day)
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def test_who_traded_and_who_is_waiting(self):
        [a, b] = self.rows(ticks=[
            tk(0, 100.0, 1000), tk(1, 100.1, 1050), tk(2, 99.9, 1080),          # 50 bought at the ask, 30 sold at the bid
            tk(4, 100.0, 1090), tk(6, 100.0, 1100, bs=100, as_=300, tb=2000, ts=6000),   # up-tick 10; unchanged 10 -> half each
            tk(12, 100.05, 1200)])
        self.assertEqual((a['n'], a['bv'], a['sv'], a['v']), (5, 65, 35, 1100))
        self.assertEqual((a['ib'], a['it']), (0.3, 0.3))                         # (4 x +0.5, 1 x -0.5) / 5
        self.assertEqual((a['bs'], a['as'], a['tb'], a['ts'], a['b'], a['k'], a['p']), (100, 300, 2000, 6000, 99.9, 100.1, 100.0))
        self.assertEqual((b['t'] - a['t'], b['bv'] + b['sv']), (10, 100))
        self.assertEqual(sum(r['bv'] + r['sv'] for r in (a, b)), 1200 - 1000)    # every traded share counted once

    def test_the_first_tick_of_the_day_is_not_counted_as_trading(self):
        [r] = self.rows(ticks=[tk(0, 100.0, 0), tk(1, 100.1, 90000)])
        self.assertEqual((r['bv'], r['sv']), (0, 0))

    def test_trade_sizes_spread_extremes_and_the_first_row(self):
        [a, b] = self.rows(ticks=[tk(0, 100.0, 1000), tk(1, 100.1, 1050, bs=100, as_=300), tk(2, 100.1, 1050), tk(3, 100.1, 1250),
                                  tk(11, 100.1, 1260)])
        self.assertEqual((a['tn'], a['mq'], a['sp'], a['il'], a['ih'], a['f']), (2, 200, 0.2, -0.5, 0.5, 1))
        self.assertNotIn('f', b)

    def test_one_wrong_tick_never_loses_the_rest_of_the_day(self):
        for bad in (tk(0, 100, 5_000_000), tk(3 * 86400, 100, 1000)):
            with self.subTest(bad=bad.time):
                f = FlowRecorder(self.tmp.name, 'x' + str(bad.daily_volume), clock=CLOCK)
                f.append(bad)
                for i in range(1, 3601):
                    f.append(tk(i, 100, 1000 + i))
                f.close()
                got = [json.loads(x) for x in f.path_for('2026-12-22').read_text().splitlines()]
                self.assertEqual(len(got), 361)
                self.assertGreater(sum(r['bv'] + r['sv'] for r in got), 3500)
                self.assertEqual(f.skipped, 1)

    def test_reordered_and_missing_volumes_count_every_share_once(self):
        for vols, want in ((((0, 1000), (1, 1500), (1, 1400), (2, 1600)), 600), (((0, 1000), (1, 0), (2, 1200)), 200),
                           (((0, 1000), (1, None), (2, 1200)), 200)):
            with self.subTest(vols=vols):
                f = FlowRecorder(self.tmp.name, f'r{want}{vols[1][1]}', clock=CLOCK)
                for s, v in vols:
                    f.append(tk(s, 100, v))
                f.close()
                [r] = [json.loads(x) for x in f.path_for('2026-12-22').read_text().splitlines()]
                self.assertEqual((r['bv'] + r['sv'], r['v'], r['f']), (want, vols[-1][1], 1))

    def test_a_killed_compression_is_cleaned_up(self):
        left = Path(self.tmp.name) / 'flow' / '2026-12-21_u1.ndjson.77.gz.tmp'
        left.write_text('x')
        FlowRecorder(self.tmp.name, 'u1', clock=CLOCK).close()
        self.assertFalse(left.exists())

    def test_a_gap_is_marked_late_ticks_ignored_and_a_new_day_starts_clean(self):
        rows = self.rows(ticks=[tk(0, 100, 1000), tk(65, 100.1, 1500), tk(63, 90, 1400), tk(66, 100, 1600)])
        self.assertEqual([(r.get('g'), r['n'], r['p']) for r in rows], [(None, 1, 100), (65, 2, 100)])
        self.assertEqual(self.f.skipped, 1)
        [n] = self.rows('2026-12-23', [tk(0, 101, 50, day=1)])
        self.assertEqual((n['bv'], n['sv'], n.get('g')), (0, 0, None))

    def test_missing_quantities_and_bad_ticks_do_no_harm(self):
        for t in (tk(0, 100, 1000, bs=0, as_=0, tb=0, ts=0), tk(1, 100, None, bs=0, as_=0, tb=0, ts=0), None):
            self.f.append(t)
        [r] = self.rows()
        self.assertEqual((r['ib'], r['it'], r['qn']), (None, None, 0))            # unknown, never "balanced"
        self.assertEqual(self.f.errors, 1)

    def test_the_feed_never_waits_or_fails(self):
        g = FlowRecorder(self.tmp.name, 'full', max_queue=5, clock=CLOCK)
        self.addCleanup(g.close)
        with g._lock:                                                            # the writer is stuck
            for i in range(50):
                g.append(tk(i, 100, 1000 + i))
        self.assertGreaterEqual(g.dropped, 40)
        self.f.append(tk(0, 100, 1000))
        with patch('builtins.open', side_effect=OSError('disk full')):
            self.f.flush(final=True)
        self.assertEqual(self.f.errors, 1)
        self.assertTrue(self.f._thread.is_alive())

    def test_restart_appends_and_scanners_do_not_share_a_file(self):
        self.rows(ticks=[tk(0, 100, 1000)])
        g = FlowRecorder(self.tmp.name, 'u1', clock=CLOCK); g.append(tk(30, 100, 1100)); g.close()
        h = FlowRecorder(self.tmp.name, '../u3', clock=CLOCK); h.append(tk(0, 100, 1000)); h.close()
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(sorted(p.name for p in (Path(self.tmp.name) / 'flow').iterdir()), ['2026-12-22_u1.ndjson', '2026-12-22_u3.ndjson'])

    def test_archive_and_many_threads(self):
        ths = [threading.Thread(target=lambda k=k: [self.f.append(tk(i, 100, 1000 + i, sym=f'NSE:S{k}-EQ')) for i in range(300)]) for k in range(8)]
        [t.start() for t in ths]; [t.join() for t in ths]
        self.assertEqual(sum(r['n'] for r in self.rows()), 2400)
        store = LocalObjectStore(Path(self.tmp.name) / 'store')
        self.assertGreater(self.f.archive('2026-12-22', store), 0)
        self.assertEqual(len(gzip.decompress(store.get(f'flow/2026-12-22_u1_{self.f._started}.ndjson.gz')).splitlines()), 240)
        self.assertEqual(self.f.archive('2020-01-01', store), 0)

    def test_the_tick_log_the_scanner_restarts_from_is_unchanged(self):
        line = tick_to_json(tk(0, 100, 1000))
        self.assertEqual(sorted(json.loads(line)), ['a', 'b', 'k', 'p', 's', 't', 'v'])
        self.assertEqual(json_to_tick(line).bid_size, 0)

    def test_the_feed_message_fields_reach_the_tick(self):
        import types
        from radar import fyers
        got = []
        class Socket:
            def __init__(self, **k): self.k = k
            def connect(self): self.k['on_message']({'type': 'sf', 'symbol': 'NSE:X-EQ', 'ltp': 100, 'exch_feed_time': int(T0.timestamp()),
                'vol_traded_today': 5, 'bid_size': 7, 'ask_size': 8, 'tot_buy_qty': 900, 'tot_sell_qty': 800, 'last_traded_qty': 12, 'bid_price': 99, 'ask_price': 101})
            def __getattr__(self, n): return lambda *a, **k: None
        ad = object.__new__(fyers.FyersAdapter); ad.app_id = ad.token = 'x'
        mod = types.ModuleType('data_ws'); mod.FyersDataSocket = Socket
        with patch.dict('sys.modules', {'fyers_apiv3.FyersWebsocket': types.SimpleNamespace(data_ws=mod), 'fyers_apiv3.FyersWebsocket.data_ws': mod}):
            ad.subscribe(['NSE:X-EQ'], got.append, lambda m: None)
        t = got[0]
        self.assertEqual((t.bid_size, t.ask_size, t.total_buy_qty, t.total_sell_qty, t.last_qty), (7, 8, 900, 800, 12))


if __name__ == '__main__':
    unittest.main()
