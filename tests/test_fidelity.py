"""P2 fidelity gate: best-state extraction from the SignalLog (ORB only) feeds the replay-vs-live diff."""
import tempfile
import types
import unittest

from server.fidelity import run, signal_log_best_states


def _row(symbol, state, strategy='ORB'):
    return types.SimpleNamespace(symbol=symbol, state=state, strategy=strategy)


class SignalLogBestStateTest(unittest.TestCase):
    def test_keeps_highest_priority_per_symbol(self):
        rows = [_row('A', 'READY'), _row('A', 'CONFIRMED'), _row('A', 'BREAKOUT_PENDING'),
                _row('B', 'RETEST_READY'), _row('B', 'CONFIRMED')]
        self.assertEqual(signal_log_best_states(rows), {'A': 'CONFIRMED', 'B': 'RETEST_READY'})

    def test_ignores_non_orb_strategy(self):
        rows = [_row('A', 'CONFIRMED', strategy='SMC'), _row('B', 'CONFIRMED', strategy='ORB')]
        self.assertEqual(signal_log_best_states(rows), {'B': 'CONFIRMED'})

    def test_ignores_untracked_states(self):
        rows = [_row('A', 'WATCH'), _row('A', 'FAILED'), _row('A', 'NONE')]
        # WATCH is tracked (lowest), FAILED/NONE are not → best is WATCH.
        self.assertEqual(signal_log_best_states(rows), {'A': 'WATCH'})

    def test_empty(self):
        self.assertEqual(signal_log_best_states([]), {})


class RunnerSmokeTest(unittest.TestCase):
    def test_no_captured_ticks_returns_clean_error(self):
        with tempfile.TemporaryDirectory() as d:
            rep = run(db=None, day='2026-01-01', user_id=1, root=d)   # empty store → no ticks
            self.assertFalse(rep['clean'])
            self.assertIn('no captured ticks', rep['error'])


if __name__ == '__main__':
    unittest.main()
