"""P5 CronJob task runner: routes to the right task, honors the trading-calendar guard, isolates
failures, and the real registry exposes every scheduler task."""
import unittest

from server import tasks


class TaskRunnerTest(unittest.TestCase):
    def _reg(self, calls):
        return {
            'daily-pnl':    (lambda: calls.append('daily-pnl'), True),    # market-day only
            'sweep-alerts': (lambda: calls.append('sweep-alerts'), False),  # always
            'boom':         (lambda: (_ for _ in ()).throw(RuntimeError('x')), False),
        }

    def test_runs_known_task(self):
        calls = []
        self.assertEqual(tasks.run('sweep-alerts', registry=self._reg(calls), market_open=False), 0)
        self.assertEqual(calls, ['sweep-alerts'])

    def test_market_day_only_skips_off_day(self):
        calls = []
        rc = tasks.run('daily-pnl', registry=self._reg(calls), market_open=False)
        self.assertEqual(rc, 0)          # clean no-op
        self.assertEqual(calls, [])      # did NOT run on a non-trading day

    def test_market_day_only_runs_on_trading_day(self):
        calls = []
        tasks.run('daily-pnl', registry=self._reg(calls), market_open=True)
        self.assertEqual(calls, ['daily-pnl'])

    def test_unknown_task_is_error(self):
        self.assertEqual(tasks.run('nope', registry=self._reg([]), market_open=True), 2)

    def test_failure_is_isolated_and_nonzero(self):
        self.assertEqual(tasks.run('boom', registry=self._reg([]), market_open=True), 1)

    def test_real_registry_has_every_scheduler_task(self):
        reg = tasks._registry()
        self.assertEqual(set(reg), {'remind-logins', 'start-scanners', 'daily-pnl', 'eod-cleanup',
                                    'supervise', 'sweep-alerts', 'sweep-journal', 'reconcile-sims'})
        for fn, market_only in reg.values():
            self.assertTrue(callable(fn))
            self.assertIsInstance(market_only, bool)


if __name__ == '__main__':
    unittest.main()
