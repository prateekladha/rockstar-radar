"""Audit 2026-12-18 (FEED + FIGURES): F-B1 holiday calendar, F-B2 crash supervisor on the 2nd day of a pod's life,
F-C once-a-day jobs marked done before they ran. Ported from audit/feed/p1_probes.py (P1) and p2_sched_journal.py."""
import asyncio
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

os.environ.setdefault('DATABASE_URL', 'sqlite://')

from radar import utils as U
from radar.utils import IST


class HolidayCalendarTest(unittest.TestCase):
    def test_the_official_2027_list_is_loaded_exactly(self):
        # NSE circular NSE/CMTR/78111 (Ref. 173/2026, 22 Dec 2026): the ten weekday closures, nothing more.
        self.assertEqual(sorted(k for k in U._HOLIDAYS if k.startswith('2027')), [
            '2027-01-26', '2027-03-10', '2027-03-22', '2027-03-26', '2027-04-14', '2027-04-15', '2027-04-19',
            '2027-05-17', '2027-06-16', '2027-10-29'])
        self.assertFalse(U.is_market_day(date(2027, 1, 26)))                # a Tuesday
        self.assertEqual(U.holiday(date(2027, 1, 26)), 'Republic Day')
        self.assertEqual(U.holiday(date(2027, 3, 26)), 'Good Friday')
        self.assertTrue(U.is_market_day(date(2027, 1, 1)))                   # New Year's Day is a session
        self.assertTrue(U.is_market_day(date(2027, 12, 24)))                 # Christmas 2027 is a Saturday
        for k in U._HOLIDAYS:
            if k.startswith('2027'):
                self.assertLess(date.fromisoformat(k).weekday(), 5, k)       # the list holds weekdays only

    def test_only_a_year_whose_official_list_is_loaded_is_complete(self):
        self.assertTrue(U.holiday_table_complete(2026))
        self.assertTrue(U.holiday_table_complete(2027))
        self.assertFalse(U.holiday_table_complete(2028))

    def test_the_gap_is_seen_a_week_ahead(self):
        self.assertIsNone(U.holiday_table_gap(date(2026, 12, 25)))          # 2027 is loaded
        self.assertIsNone(U.holiday_table_gap(date(2027, 12, 18)))          # 25 Dec is still 2027
        self.assertEqual(U.holiday_table_gap(date(2027, 12, 26)), 2028)     # 1 Jan 2028 is within 7 days
        self.assertEqual(U.holiday_table_gap(date(2028, 1, 4)), 2028)

    def test_previous_weekday_skips_holidays(self):
        self.assertEqual(U.previous_weekday(date(2026, 12, 28)), date(2026, 12, 24))    # Mon -> Thu (Fri = Christmas)
        self.assertEqual(U.previous_market_day(date(2026, 12, 28)), date(2026, 12, 24))
        self.assertEqual(U.previous_weekday(date(2027, 1, 27)), date(2027, 1, 25))      # over Republic Day
        self.assertEqual(U.previous_weekday(date(2026, 12, 21)), date(2026, 12, 18))    # a plain weekend
        self.assertEqual(U.previous_weekday(date(2026, 11, 9)), date(2026, 11, 8))      # Muhurat Sunday is a session

    def test_pipeline_health_warns_in_a_plain_sentence(self):
        from server.routers import pipeline as pv
        self.assertIsNone(pv._calendar_item(datetime(2026, 12, 28, 10, 0, tzinfo=IST)))
        it = pv._calendar_item(datetime(2027, 12, 28, 10, 0, tzinfo=IST))
        self.assertEqual((it['key'], it['status']), ('calendar', 'warn'))
        self.assertIn('official NSE holiday list for 2028 is not loaded', it['text'])


class _Clock:
    def __init__(self, seq, cur):
        self.seq, self.i, self.cur = list(seq), 0, cur

    def __call__(self):
        if self.i >= len(self.seq):
            raise KeyboardInterrupt
        v = self.seq[self.i]
        self.i += 1
        self.cur[0] = v
        return v


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        from server import scheduler as S
        self.S = S
        self._saved = (S._DONE_PATH, dict(S._done), S._last_supervise_min, S._last_supervise_day, dict(S._tries))
        S._DONE_PATH = Path(tempfile.mkdtemp()) / 'done.json'
        S._done.clear(); S._tries.clear()
        S._last_supervise_min = S._last_supervise_day = None

    def tearDown(self):
        S = self.S
        S._DONE_PATH = self._saved[0]
        S._done.clear(); S._done.update(self._saved[1])
        S._last_supervise_min, S._last_supervise_day = self._saved[2], self._saved[3]
        S._tries.clear(); S._tries.update(self._saved[4])

    def run_loop(self, times, **jobs):
        """Drive run_scheduler over the given clock readings; every job is a no-op unless given in `jobs`."""
        S, cur, calls = self.S, [None], []
        clock = _Clock(times, cur)

        async def nosleep(_):
            return None
        pats = [mock.patch.object(S, 'now_ist', clock), mock.patch.object(S.asyncio, 'sleep', nosleep),
                mock.patch.object(S, '_supervise_scanners', lambda: calls.append(cur[0].strftime('%d %H:%M'))),
                mock.patch.object(S, '_swing_due', lambda t: False), mock.patch.object(S, '_swing_exec_due', lambda n: False),
                mock.patch.object(S, '_is_trading_day', lambda d: True)]
        for n in ('_start_all_scanners', '_remind_logins', '_daily_pnl_summary', '_eod_cleanup', '_sweep_alerts',
                  '_sweep_journal', '_reconcile_sims'):
            pats.append(mock.patch.object(S, n, jobs.get(n, lambda: None)))
        for p in pats:
            p.start()
        try:
            asyncio.run(S.run_scheduler())
        except KeyboardInterrupt:
            pass
        finally:
            for p in pats:
                p.stop()
        return calls

    @staticmethod
    def T(d, hh, mm):
        return datetime(2026, 12, d, hh, mm, tzinfo=IST)

    def test_the_supervisor_also_works_on_the_second_day_of_a_pod(self):
        T = self.T
        day1 = [T(17, 9, 8), T(17, 9, 10), T(17, 12, 0), T(17, 15, 34)]
        day2 = [T(18, 9, 8), T(18, 9, 10), T(18, 9, 30), T(18, 11, 0), T(18, 13, 0), T(18, 15, 30)]
        calls = self.run_loop(day1 + day2)
        self.assertEqual([c for c in calls if c.startswith('17')], ['17 09:08', '17 09:10', '17 12:00', '17 15:34'])
        # before the fix: nothing on the 18th (the minute counter stayed at 15:34 of the 17th)
        self.assertEqual([c for c in calls if c.startswith('18')],
                         ['18 09:08', '18 09:10', '18 09:30', '18 11:00', '18 13:00', '18 15:30'])

    def test_supervision_is_still_spaced_within_a_day(self):
        T = self.T
        calls = self.run_loop([T(17, 9, 8), T(17, 9, 8), T(17, 9, 9), T(17, 9, 10)])
        self.assertEqual(calls, ['17 09:08', '17 09:10'])

    def test_a_daily_job_that_fails_is_not_marked_done_and_is_retried_with_a_cap(self):
        S, T = self.S, self.T
        runs = []

        def start():
            runs.append(1)
            if len(runs) < 2:
                raise RuntimeError('db down')
        with mock.patch.object(S, '_DAILY_RETRY_SECONDS', 0):
            self.run_loop([T(17, 9, 8), T(17, 9, 9), T(17, 9, 10), T(17, 9, 11)], _start_all_scanners=start)
        self.assertEqual(len(runs), 2)                         # failed once, tried again, succeeded, then left alone
        self.assertEqual(S._done.get('start'), '2026-12-17')

        S._done.clear(); S._tries.clear(); runs.clear()

        def always():
            runs.append(1)
            raise RuntimeError('still down')
        with mock.patch.object(S, '_DAILY_RETRY_SECONDS', 0):
            self.run_loop([T(17, 9, 8 + i) for i in range(8)], _start_all_scanners=always)
        self.assertEqual(len(runs), S._DAILY_MAX_TRIES)        # capped
        self.assertNotEqual(S._done.get('start'), '2026-12-17')   # and never recorded as done

    def test_retries_are_spaced_out(self):
        S, T = self.S, self.T
        runs = []

        def always():
            runs.append(1)
            return False
        self.run_loop([T(17, 15, 41), T(17, 15, 41), T(17, 15, 41)], _eod_cleanup=always)
        self.assertEqual(len(runs), 1)                         # 20-second ticks do not hammer a failing job

    def test_a_job_that_succeeded_runs_once(self):
        runs = []
        self.run_loop([self.T(17, 8, 31), self.T(17, 8, 32), self.T(17, 8, 33)], _remind_logins=lambda: runs.append(1))
        self.assertEqual(len(runs), 1)
        self.assertEqual(self.S._done.get('remind'), '2026-12-17')

    def test_the_daily_pnl_halves_are_remembered_separately(self):
        """A retry after the owner summary failed must not DM every user a second time."""
        S = self.S
        sent = {'users': 0, 'owner': 0}

        def users(db, **_kw):
            sent['users'] += 1
            return 2

        def owner(db):
            sent['owner'] += 1
            return sent['owner'] > 1                           # not delivered the first time
        now = self.T(17, 15, 36)
        with mock.patch.object(S, 'SessionLocal', lambda: mock.MagicMock()), mock.patch.object(S, 'now_ist', lambda: now), \
                mock.patch('server.notifications.notify_user_daily_pnl', users), \
                mock.patch('server.notifications.notify_daily_pnl', owner):
            self.assertFalse(S._daily_pnl_summary())
            self.assertTrue(S._daily_pnl_summary())
            self.assertTrue(S._daily_pnl_summary())
        self.assertEqual(sent, {'users': 1, 'owner': 2})

    def test_one_loud_calendar_line_per_day(self):
        S, T = self.S, self.T
        lines = []
        # A year whose list is not loaded: 2027 is (22 Dec 2026), so pretend it is missing to drive the warning.
        with mock.patch('builtins.print', lambda *a, **k: lines.append(' '.join(str(x) for x in a))), \
                mock.patch.object(U, '_HOLIDAY_YEARS_COMPLETE', {2026}):
            self.run_loop([T(28, 8, 0), T(28, 8, 1), T(28, 12, 0), T(29, 8, 0)])
        cal = [ln for ln in lines if 'holiday calendar' in ln]
        self.assertEqual(len(cal), 2)                          # the 28th and the 29th, once each
        self.assertIn('official NSE 2027 holiday list is NOT loaded', cal[0])
        lines.clear()
        S._done.clear()
        with mock.patch('builtins.print', lambda *a, **k: lines.append(' '.join(str(x) for x in a))):
            self.run_loop([T(16, 8, 0)])
        self.assertEqual([ln for ln in lines if 'holiday calendar' in ln], [])


if __name__ == '__main__':
    unittest.main()
