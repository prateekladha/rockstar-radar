"""P2 hardening (2026-12-19): the flag-ON resume path must be bounded in time and memory, must fall back
cleanly - BOTH engines - on any error, must not fire any engine hook while re-living the session, and the
snapshot writer must survive changes to SymbolState. Also P1: the tick log's writer is safe to flush from
another thread and its roll-up is memory-bounded and single-shipper."""
import csv
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from radar.models import Candle, Instrument, Tick
from radar.utils import IST
from tests.test_resume import CFG, DAY, OPEN, SYMS, make_session, new_engine, write_inputs


def smc_engine_with_history():
    from radar.smc_engine import SMCEngine
    smc = SMCEngine([Instrument(s, 'X') for s in SYMS], CFG)
    start = OPEN - timedelta(days=1)
    for i, s in enumerate(SYMS):
        bars, px = [], 100.0 + 3 * i
        for k in range(130):
            px = round(px + (0.4 if (k // 7) % 2 else -0.35), 2)
            bars.append(Candle(start + timedelta(minutes=5 * k), px, px + 0.5, px - 0.5, px + 0.1, 1000 + 10 * k))
        smc.load_historical_candles(s, bars)
    return smc


class BootFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        ticks, officials = make_session(11)
        self.stop = OPEN + timedelta(minutes=50)
        self.journal = write_inputs(self.tmp.name, [t for t in ticks if t.time <= self.stop],
                                    [o for o in officials if o[0] <= self.stop])
        with self.journal.events_path.open('w', newline='') as f:
            w = csv.writer(f)
            w.writerow(['time_ist', 'symbol', 'side', 'status', 'score', 'last_seen_price', 'rvol', 'orb_level', 'note',
                        'entry', 'stop', 'target', 'estimated_net_rr', 'delivered_time_ist', 'detection_lag_seconds'])
        for p in (patch.dict(os.environ, {'RADAR_TICKSTORE_DIR': self.tmp.name}), patch('radar.service.write_health'),
                  patch('radar.service.now_ist', return_value=self.stop + timedelta(minutes=5))):
            p.start(); self.addCleanup(p.stop)
        os.environ.pop('RADAR_TICKSTORE_PAR', None)
        from radar import service
        stamp = service._alive_path(self.tmp.name, DAY, 'u1'); stamp.parent.mkdir(parents=True)
        stamp.write_text((self.stop - timedelta(seconds=5)).isoformat())

    def go(self, smc=None, env=None):
        from radar import service
        eng = new_engine()
        with patch.dict(os.environ, env or {}):
            fell_back, crash = service._resume_or_fall_back(eng, smc, self.journal, CFG, 'u1')
        return eng, fell_back, crash

    def marker(self):
        from radar import service
        return service._resume_marker(self.tmp.name, DAY, 'u1').read_text()


class BudgetTest(BootFixture):
    def test_a_resume_over_its_time_budget_falls_back_and_leaves_smc_as_it_was(self):
        smc = smc_engine_with_history()
        before = {s: [(c.at, c.close) for c in st.candles] for s, st in smc.states.items()}
        eng, fell_back, crash = self.go(smc, {'RADAR_RESUME_MAX_SECONDS': '0'})
        self.assertGreater(fell_back, 0)                     # the old restore ran
        self.assertIsNone(crash)
        self.assertIn('ResumeBudgetExceeded', self.marker())
        after = {s: [(c.at, c.close) for c in st.candles] for s, st in smc.states.items()}
        self.assertEqual(before, after)                      # no half-replayed live bars left in SMC

    def test_within_budget_the_resume_succeeds_with_smc_attached(self):
        smc = smc_engine_with_history()
        eng, fell_back, crash = self.go(smc, {'RADAR_RESUME_MAX_SECONDS': '600', 'RADAR_RESUME_MAX_RSS_GROWTH_MB': '4096'})
        self.assertEqual(fell_back, 0)
        self.assertIsNotNone(crash)
        self.assertTrue(self.marker().startswith('done'))
        self.assertTrue(any(c.at.date() == DAY for c in smc.states[SYMS[0]].candles))   # SMC saw today's bars

    def test_a_failed_resume_is_not_retried_the_same_day(self):
        self.go(None, {'RADAR_RESUME_MAX_SECONDS': '0'})
        with patch('radar.resume.resume_session') as never:
            _, fell_back, _ = self.go(None)
        never.assert_not_called()
        self.assertGreater(fell_back, 0)

    def test_guard_limits(self):
        from radar.resume import ResumeBudgetExceeded, make_guard
        t = [0.0]
        g = make_guard(10, None, clock=lambda: t[0], rss_mb=lambda: None)
        g('ok'); t[0] = 11
        with self.assertRaises(ResumeBudgetExceeded):
            g('late')
        rss = [500.0]
        g = make_guard(None, 100, clock=lambda: 0.0, rss_mb=lambda: rss[0])
        rss[0] = 590; g('fine')
        rss[0] = 601
        with self.assertRaises(ResumeBudgetExceeded):
            g('grown')
        g = make_guard(None, 100, clock=lambda: 0.0, rss_mb=lambda: None)    # memory unreadable: no limit
        g('x')


class ReviewFixesTest(BootFixture):
    """Review 2026-12-19: marker order, pod memory, hooks restored on any error, bad bytes in a journal."""

    def test_the_started_marker_is_on_disk_before_the_smc_copy(self):
        from radar import service
        seen = []
        real = __import__('radar.resume', fromlist=['smc_save']).smc_save

        def spy(smc):
            seen.append(service._resume_marker(self.tmp.name, DAY, 'u1').read_text())
            return real(smc)
        with patch('radar.resume.smc_save', side_effect=spy):
            self.go(smc_engine_with_history())
        self.assertTrue(seen and seen[0].startswith('started'), seen)

    def test_pod_memory_near_its_limit_aborts_the_resume(self):
        from radar.resume import ResumeBudgetExceeded, make_guard
        pod = [(900.0, 1536.0)]
        g = make_guard(None, None, clock=lambda: 0.0, rss_mb=lambda: None, pod_mb=lambda: pod[0])
        g('ok')
        pod[0] = (1400.0, 1536.0)
        with self.assertRaises(ResumeBudgetExceeded):
            g('pod')
        g = make_guard(None, None, clock=lambda: 0.0, rss_mb=lambda: None, pod_mb=lambda: None)
        g('no cgroup info: no limit')

    def test_cgroup_reader(self):
        import radar.resume as rr
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        (Path(d.name) / 'memory.current').write_text(str(800 * 1024 * 1024))
        (Path(d.name) / 'memory.max').write_text(str(1536 * 1024 * 1024))
        self.assertEqual(rr.pod_memory_mb(root=d.name), (800.0, 1536.0))
        (Path(d.name) / 'memory.stat').write_text('anon 1\ninactive_file ' + str(300 * 1024 * 1024) + '\n')
        self.assertEqual(rr.pod_memory_mb(root=d.name), (500.0, 1536.0))   # page cache is not counted
        (Path(d.name) / 'memory.max').write_text('max')
        self.assertIsNone(rr.pod_memory_mb(root=d.name))                    # unlimited
        v1 = Path(d.name) / 'v1'; (v1 / 'memory').mkdir(parents=True)
        (v1 / 'memory' / 'memory.usage_in_bytes').write_text(str(100 * 1024 * 1024))
        (v1 / 'memory' / 'memory.limit_in_bytes').write_text(str(200 * 1024 * 1024))
        self.assertEqual(rr.pod_memory_mb(root=str(v1)), (100.0, 200.0))

    def test_bad_bytes_in_the_journals_never_crash_the_boot_and_hooks_come_back(self):
        from radar import service
        p = self.journal.candles_path
        p.write_bytes(p.read_bytes() + b'\xff\xfe bad\n')
        q = self.journal.events_path
        q.write_bytes(q.read_bytes() + b'\xff,\xfe\n')
        eng = new_engine()
        hook = lambda *a, **k: None
        eng.on_signal = hook
        fell_back, crash = service._resume_or_fall_back(eng, None, self.journal, CFG, 'u1')
        self.assertIs(eng.on_signal, hook)
        self.assertEqual(fell_back, 0)                                         # the bad line is skipped
        self.assertTrue(all(st.opening is not None for st in eng.states.values()))

    def test_hooks_come_back_when_reading_the_journal_fails(self):
        from radar.aggregator import LiveCandleBuilder
        from radar.resume import resume_session
        eng = new_engine()
        hook = lambda *a, **k: None
        eng.on_signal = hook
        with patch('radar.resume.read_journal_candles', side_effect=RuntimeError('disk')):
            with self.assertRaises(RuntimeError):
                resume_session(eng, None, self.journal, self.tmp.name, self.stop, LiveCandleBuilder(bar_minutes=5), CFG)
        self.assertIs(eng.on_signal, hook)


class HookMutingTest(unittest.TestCase):
    def test_no_hook_fires_while_replaying_and_all_are_put_back(self):
        from radar.aggregator import LiveCandleBuilder
        from radar.resume import resume_session
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        ticks, officials = make_session(5, minutes=40)
        j = write_inputs(tmp.name, ticks, officials)
        eng = new_engine()
        fired = []
        sig_hook = lambda s: fired.append(('signal', s))
        eng.on_signal = sig_hook
        eng.on_decision = lambda *a: fired.append(('decision', a))       # a hook a future engine might grow
        smc = SimpleNamespace(process_candle=lambda *a: None, process_tick=lambda *a: None,
                              on_alert=lambda *a: fired.append(('smc', a)))
        resume_session(eng, smc, j, tmp.name, OPEN + timedelta(minutes=40), LiveCandleBuilder(bar_minutes=5), CFG)
        self.assertEqual(fired, [])
        self.assertTrue(eng.events)                                       # it did replay signals...
        self.assertIs(eng.on_signal, sig_hook)                            # ...silently, and the hooks are back
        self.assertTrue(callable(eng.on_decision))
        self.assertTrue(callable(smc.on_alert))


class SnapshotRobustnessTest(unittest.TestCase):
    def test_serialize_state_survives_missing_and_extra_fields(self):
        from radar.snapshot import DIFF_FIELDS, serialize_state
        bare = SimpleNamespace(state='WATCH')                             # a SymbolState that lost most fields
        row = serialize_state(bare)
        for f in DIFF_FIELDS:
            self.assertIn(f, row)
        rich = SimpleNamespace(state='RETEST_READY', side='LONG', confirmed_side='LONG', entry=10, stop=9, target=12,
                               net_rr=2, opening=Candle(OPEN, 9.5, 10, 9, 9.8, 1), confirmed_at=OPEN, score=70,
                               held_ts={1, 2}, invalidation_ts={3}, gap_ts=set(), some_new_field=object())
        row = serialize_state(rich)
        self.assertEqual((row['or_high'], row['held_bars'], row['invalidation_bars']), (10.0, 2, 1))
        json.dumps(row)

    def test_state_trail_keeps_only_changes_inside_the_session(self):
        from radar.snapshot import state_trail, write_snapshot
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        def snap(hh, mm, state, entry=None):
            at = datetime(2026, 12, 16, hh, mm, tzinfo=IST)
            write_snapshot(tmp.name, '2026-12-16', at, {'at': at.isoformat(), 'states': {
                'NSE:BEL-EQ': {'state': state, 'side': 'LONG', 'entry': entry}}}, 'u1')
        snap(0, 38, 'WAIT_OR')                                            # a scanner left up overnight: ignored
        snap(9, 20, 'WAIT_OR'); snap(9, 25, 'WAIT_OR'); snap(9, 30, 'CONFIRMED', 101.0)
        snap(9, 35, 'CONFIRMED', 101.0); snap(9, 40, 'RETEST_READY', 101.0)
        (Path(tmp.name) / 'snapshots' / '2026-12-16' / '094500_u1.json').write_text('{broken')
        trail = state_trail(tmp.name, '2026-12-16', 'NSE:BEL-EQ', 'u1')
        self.assertEqual([t['state'] for t in trail], ['WAIT_OR', 'CONFIRMED', 'RETEST_READY'])
        self.assertEqual(state_trail(tmp.name, '2026-12-16', 'NSE:BEL-EQ', 'u3'), [])


class TickLogTest(unittest.TestCase):
    def test_flushing_from_another_thread_never_splices_lines(self):
        from radar.tickstore import TickLog, read_ticks
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        log = TickLog(tmp.name, flush_every=7)
        stop = threading.Event()

        def flusher():
            while not stop.is_set():
                log.flush()
        th = threading.Thread(target=flusher); th.start()
        n = 20000
        for i in range(n):
            log.append(Tick('NSE:AAA-EQ', 100 + (i % 50) / 10, OPEN + timedelta(seconds=i // 10), daily_volume=i))
        stop.set(); th.join(); log.close()
        lines = (Path(tmp.name) / 'ticks' / f'{DAY}.ndjson').read_text().splitlines()
        for ln in lines:
            json.loads(ln)                                                # every line whole
        self.assertEqual(len(lines) + log.dropped, n)
        self.assertEqual(sum(1 for _ in read_ticks(tmp.name, str(DAY))), len(lines))
        self.assertEqual(log.stats()['written'], len(lines))

    def test_roll_up_streams_round_trips_and_has_one_shipper(self):
        from radar.tickstore import LocalObjectStore, TickLog, read_ticks
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        log = TickLog(tmp.name)
        for i in range(3000):
            log.append(Tick('NSE:AAA-EQ', 100.0 + i % 7, OPEN + timedelta(seconds=i), daily_volume=i))
        store = LocalObjectStore(Path(tmp.name) / 'archive')
        log.close()               # (a tick the writer thread holds mid-flight goes into the NEXT roll-up)
        self.assertGreater(log.roll_up(str(DAY), store), 0)
        self.assertFalse(list((Path(tmp.name) / 'ticks').glob('*.tmp')))  # temp file cleaned up
        other = tempfile.TemporaryDirectory(); self.addCleanup(other.cleanup)
        got = list(read_ticks(other.name, str(DAY), store=store))         # no local file: read from the archive
        self.assertEqual(len(got), 3000)
        # a second process shipping the same day at the same moment skips
        import fcntl
        lock = Path(tmp.name) / 'ticks' / f'{DAY}.ndjson.rollup.lock'
        log2 = TickLog(tmp.name)
        with open(lock, 'a') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.assertEqual(log2.roll_up(str(DAY), store), 0)
        self.assertGreater(log2.roll_up(str(DAY), store), 0)
        log2.close()


class RollupTempCleanupTest(unittest.TestCase):
    def test_stale_temp_files_from_a_killed_roll_up_are_removed_fresh_ones_kept(self):
        import time
        from radar.tickstore import LocalObjectStore, TickLog
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        log = TickLog(tmp.name)
        log.append(Tick('NSE:AAA-EQ', 100.0, OPEN, daily_volume=1)); log.close()
        d = Path(tmp.name) / 'ticks'
        stale = d / f'{DAY}.ndjson.4242.gz.tmp'; stale.write_bytes(b'x' * 10)
        old = time.time() - 3 * 3600
        os.utime(stale, (old, old))
        fresh = d / '2026-11-04.ndjson.4343.gz.tmp'; fresh.write_bytes(b'y')     # another day, being shipped now
        log.roll_up(str(DAY), LocalObjectStore(Path(tmp.name) / 'archive'))
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())


if __name__ == '__main__':
    unittest.main()
