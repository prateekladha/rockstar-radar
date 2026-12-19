"""P3: pipeline health alerts - what counts as broken, and that people are told once (confirmed, reminded
hourly, recovered), never spammed."""
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from radar.utils import IST
from server import pipeline_alerts as pa

NOW = datetime(2026, 12, 16, 10, 40, tzinfo=IST)        # a Wednesday, market open


def state(**kw):
    rows = [{'symbol': f'NSE:S{i}-EQ', 'stale': False} for i in range(100)]
    return {'monitored': 100, 'received_ticks': 100, 'anchors_ready': 100, 'all': rows, **kw}


class ScannerFindingsTest(unittest.TestCase):
    def kinds(self, **kw):
        args = dict(owner_id=3, running=True, state=state(), health={'ok': True}, alive_age=4.0, snap_age=100.0,
                    now=NOW, snapshot_every=300)
        args.update(kw)
        return sorted(f.kind for f in pa.scanner_findings(**args))

    def test_healthy_scanner_is_quiet(self):
        self.assertEqual(self.kinds(), [])

    def test_each_failure_is_named(self):
        self.assertEqual(self.kinds(running=False, state=None), ['scanner_down'])
        self.assertEqual(self.kinds(state=state(all=[{'stale': True}] * 100)), ['feed_stale'])
        self.assertEqual(self.kinds(state=state(received_ticks=30)), ['not_ticking'])
        self.assertEqual(self.kinds(state=state(anchors_ready=50)), ['anchors_missing'])
        self.assertEqual(self.kinds(alive_age=200.0), ['not_alive'])
        self.assertEqual(self.kinds(snap_age=900.0), ['snapshots'])
        self.assertEqual(self.kinds(state=state(halted=True, feed_health='HALTED - limit')), ['halted'])
        h = {'ok': False, 'rate_limited': True, 'reason': 'daily API limit', 'at': '2026-12-16T05:00:00+00:00'}
        found = pa.scanner_findings(3, True, state(), h, 4.0, 10.0, NOW, 300)
        self.assertEqual([f.kind for f in found], ['halted'])
        self.assertIn('daily API limit', found[0].text)

    def test_a_flag_from_before_todays_session_is_ignored(self):
        h = {'ok': False, 'need_login': True, 'at': '2026-12-15T20:00:00+00:00'}    # 01:30 IST today
        self.assertEqual(self.kinds(health=h), [])

    def test_starting_scanner_and_early_morning_are_not_failures(self):
        self.assertEqual(self.kinds(state={'offline': True}), [])
        early = NOW.replace(hour=9, minute=18)
        self.assertEqual(self.kinds(state=state(anchors_ready=0, received_ticks=10), now=early), [])

    def test_platform(self):
        self.assertEqual([f.kind for f in pa.platform_findings(False, 10.0, True)], ['engine_lease'])
        self.assertEqual([f.kind for f in pa.platform_findings(True, 400.0, True)], ['tick_capture'])
        self.assertEqual(pa.platform_findings(True, 400.0, False), [])


class DebouncerTest(unittest.TestCase):
    def setUp(self):
        self.d = pa.Debouncer()
        self.f = pa.Finding('feed_stale:u3', 'feed_stale', 3, 'feed quiet')

    def step(self, at, findings):
        return self.d.step(findings, at, lambda f: [f'u{f.user_id}'] if f.user_id else ['support', 'u3'])

    def test_confirm_remind_recover(self):
        t = NOW
        self.assertEqual(self.step(t, [self.f]), [])                              # first sight: not yet news
        self.assertEqual(self.step(t + timedelta(seconds=30), [self.f]), [])      # still inside the confirm window
        msgs = self.step(t + timedelta(seconds=61), [self.f])
        self.assertEqual([r for r, _ in msgs], ['u3']); self.assertIn('feed quiet', msgs[0][1])
        for k in range(2, 60):                                                    # an hour of the same: silence
            self.assertEqual(self.step(t + timedelta(minutes=k), [self.f]), [])
        self.assertEqual(len(self.step(t + timedelta(minutes=62), [self.f])), 1)  # one hourly reminder
        rec = self.step(t + timedelta(minutes=63), [])
        self.assertEqual(len(rec), 1); self.assertIn('Recovered', rec[0][1])
        self.assertEqual(self.step(t + timedelta(minutes=64), []), [])

    def test_a_blip_is_never_reported_and_never_recovers(self):
        self.assertEqual(self.step(NOW, [self.f]), [])
        self.assertEqual(self.step(NOW + timedelta(seconds=60), []), [])

    def test_daily_cap_and_new_day(self):
        t = NOW
        sent = 0
        for k in range(200):                                                     # flapping every two minutes
            at = t + timedelta(minutes=2 * k)
            sent += len(self.step(at, [self.f] if k % 3 != 2 else []))
        # alerts are capped; each recovery closes one alert that was sent, so at most twice the cap in all
        self.assertLessEqual(sent, 2 * pa.MAX_PER_DAY)
        self.assertLessEqual(self.d.state['sent']['u3'], 2 * pa.MAX_PER_DAY)
        self.step(t + timedelta(days=1), [self.f])
        self.assertEqual(len(self.step(t + timedelta(days=1, seconds=61), [self.f])), 1)   # new day, new budget

    def test_platform_findings_reach_support_and_traders(self):
        g = pa.Finding('engine_lease', 'engine_lease', None, 'no engine')
        self.step(NOW, [g])
        self.assertEqual(sorted(r for r, _ in self.step(NOW + timedelta(seconds=61), [g])), ['support', 'u3'])


class RunOnceTest(unittest.TestCase):
    def test_window_switch_and_delivery_errors(self):
        pa._debouncer = pa.Debouncer()
        f = pa.Finding('engine_lease', 'engine_lease', None, 'no engine')
        out = []
        with patch.object(pa, 'collect', return_value=([f], [3])), patch.object(pa, '_save_state'):
            self.assertEqual(pa.run_once(None, NOW.replace(hour=8), deliver=lambda r, t: out.append(r)), [])
            pa.run_once(None, NOW, deliver=lambda r, t: out.append(r))
            with patch.dict(os.environ, {'RADAR_PIPELINE_ALERTS': '0'}):
                self.assertEqual(pa.run_once(None, NOW + timedelta(seconds=70), deliver=lambda r, t: out.append(r)), [])

            def broken(r, t):
                raise RuntimeError('telegram down')
            msgs = pa.run_once(None, NOW + timedelta(seconds=70), deliver=broken)   # never raises
        self.assertEqual(sorted(r for r, _ in msgs), ['support', 'u3'])
        with patch.object(pa, 'collect', side_effect=RuntimeError('db down')):
            self.assertEqual(pa.run_once(None, NOW), [])
        pa._debouncer = None


if __name__ == '__main__':
    unittest.main()


class ReviewFixesTest(unittest.TestCase):
    def test_recovered_is_never_swallowed_by_the_daily_cap(self):
        d = pa.Debouncer()
        f = pa.Finding('feed_stale:u3', 'feed_stale', 3, 'quiet')
        rec = lambda x: ['u3']
        d.step([f], NOW, rec); d.step([f], NOW + timedelta(seconds=61), rec)          # alerted
        d.state['sent']['u3'] = pa.MAX_PER_DAY                                       # cap reached meanwhile
        out = d.step([], NOW + timedelta(minutes=5), rec)
        self.assertEqual(len(out), 1); self.assertIn('Recovered', out[0][1])

    def test_support_has_its_own_cap(self):
        d = pa.Debouncer()
        d.state = {'day': NOW.date().isoformat(), 'open': {}, 'sent': {'u3': pa.MAX_PER_DAY}}
        g = pa.Finding('engine_lease', 'engine_lease', None, 'no engine')
        rec = lambda x: ['support', 'u3']
        d.step([g], NOW, rec)
        self.assertEqual([r for r, _ in d.step([g], NOW + timedelta(seconds=61), rec)], ['support'])

    def test_a_hung_scanner_never_blocks_the_check(self):
        import threading, time
        from types import SimpleNamespace
        gate = threading.Event()
        self.addCleanup(gate.set)

        class Hung:
            def scanner_status(self):
                return {'running': True}

            def live_state(self):
                gate.wait(30)
                return {}
        conn = SimpleNamespace(user_id=3)
        with patch('server.scanners.connected_brokers', return_value=[conn]), \
             patch('server.scanners._token_is_fresh_today', return_value=True), \
             patch.dict('server.scanners._scanners', {'u3': Hung()}), \
             patch.object(pa, 'SCANNER_CALL_TIMEOUT', 0.3):
            db = SimpleNamespace(get=lambda *a: None)
            t0 = time.monotonic()
            findings, trading = pa.collect(db, NOW)
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(trading, [3])
        self.assertEqual([f.kind for f in findings], ['engine_lease'])   # hung scanner = unknown, not a false alarm


class DayParamTest(unittest.TestCase):
    def test_bad_day_is_rejected(self):
        from types import SimpleNamespace
        from server.routers import pipeline as pv
        req = SimpleNamespace(headers={})
        with patch('server.scanners.INTERNAL_TOKEN', ''):
            res = pv.internal_state_trail(1, 'NSE:BEL-EQ', '../../etc', req, SimpleNamespace())
        self.assertEqual(res.status_code, 400)
        res = pv.stock_drilldown('BEL', day='2026-13-99', user=SimpleNamespace(id=1), db=SimpleNamespace())
        self.assertEqual(res.status_code, 400)


class SchedulerHookTest(unittest.TestCase):
    def test_one_check_at_a_time_and_the_flag_is_cleared(self):
        from server import scheduler as sch
        sch._pipeline.update(last=0.0, running=False)
        self.assertTrue(sch._pipeline_alerts_due())
        self.assertFalse(sch._pipeline_alerts_due())                 # still running
        with patch('server.pipeline_alerts.run_once', side_effect=RuntimeError('x')), \
             patch.object(sch, 'SessionLocal'):
            sch._pipeline_alerts()                                    # never raises
        self.assertFalse(sch._pipeline['running'])
        self.assertFalse(sch._pipeline_alerts_due())                 # cadence
