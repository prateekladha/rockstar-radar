"""No NEW auto-trade entries after a configurable per-user cutoff (default 14:30 IST).

The cutoff gates ENTRIES only — it must not touch exits or the square-off — and it must be an
editable, HH:MM-validated config key so PATCH /api/settings accepts a per-user override. Sim mode
runs on an accelerated/arbitrary wall clock, so the real-time cutoff never applies there."""
import json
import os
import unittest
from datetime import datetime
from unittest.mock import patch

from radar.control import ControlError, validate_config_patch
from server.order_engine import _entries_cut_off


def _at(hhmm: str):
    h, m = (int(x) for x in hhmm.split(':'))
    return datetime(2026, 11, 26, h, m, 0)


class NewTradeCutoffConfigTest(unittest.TestCase):
    def test_editable_and_time_validated(self):
        self.assertEqual(validate_config_patch({'new_trade_cutoff': '14:30'}), {'new_trade_cutoff': '14:30'})
        self.assertEqual(validate_config_patch({'new_trade_cutoff': '13:15'}), {'new_trade_cutoff': '13:15'})

    def test_bad_cutoff_rejected(self):
        with self.assertRaises(ControlError):
            validate_config_patch({'new_trade_cutoff': '26:10'})
        with self.assertRaises(ControlError):
            validate_config_patch({'new_trade_cutoff': 'noon'})

    def test_shipped_default_is_1430(self):
        cfg = json.loads(open(os.path.join(os.path.dirname(__file__), '..', 'config.json'),
                              encoding='utf-8').read())
        self.assertEqual(cfg.get('new_trade_cutoff'), '14:30')


class EntriesCutOffTest(unittest.TestCase):
    CFG = {'new_trade_cutoff': '14:30'}

    def test_entries_allowed_before_cutoff(self):
        with patch('radar.utils.now_ist', return_value=_at('14:29')):
            self.assertFalse(_entries_cut_off({}, self.CFG, sim=False))

    def test_entries_blocked_at_and_after_cutoff(self):
        with patch('radar.utils.now_ist', return_value=_at('14:30')):
            self.assertTrue(_entries_cut_off({}, self.CFG, sim=False))
        with patch('radar.utils.now_ist', return_value=_at('15:05')):
            self.assertTrue(_entries_cut_off({}, self.CFG, sim=False))

    def test_per_user_override_beats_global(self):
        sdata = {'new_trade_cutoff': '13:00'}
        with patch('radar.utils.now_ist', return_value=_at('13:30')):
            self.assertTrue(_entries_cut_off(sdata, self.CFG, sim=False))   # past the user's earlier cutoff
        sdata = {'new_trade_cutoff': '15:00'}
        with patch('radar.utils.now_ist', return_value=_at('14:40')):
            self.assertFalse(_entries_cut_off(sdata, self.CFG, sim=False))  # user pushed it later

    def test_sim_always_bypasses_cutoff(self):
        with patch('radar.utils.now_ist', return_value=_at('15:30')):
            self.assertFalse(_entries_cut_off({}, self.CFG, sim=True))

    def test_falls_back_to_1430_when_unset(self):
        with patch('radar.utils.now_ist', return_value=_at('14:31')):
            self.assertTrue(_entries_cut_off({}, {}, sim=False))
        with patch('radar.utils.now_ist', return_value=_at('14:29')):
            self.assertFalse(_entries_cut_off({}, {}, sim=False))


class RetestEntryWindowTest(unittest.TestCase):
    """A RETEST_READY opens a new position only while it is fresh (the radar's 5-minute entry window)."""
    def test_fresh_retest_is_entered_and_an_old_one_is_not(self):
        from server.order_engine import _retest_too_old
        self.assertFalse(_retest_too_old({'state': 'RETEST_READY', 'signal_age_sec': 40}, 300, sim=False))
        self.assertFalse(_retest_too_old({'state': 'RETEST_READY', 'signal_age_sec': 300}, 300, sim=False))
        self.assertTrue(_retest_too_old({'state': 'RETEST_READY', 'signal_age_sec': 2700}, 300, sim=False))

    def test_unknown_age_practice_mode_and_other_states_are_not_blocked_here(self):
        from server.order_engine import _retest_too_old
        self.assertFalse(_retest_too_old({'state': 'RETEST_READY'}, 300, sim=False))
        self.assertFalse(_retest_too_old({'state': 'RETEST_READY', 'signal_age_sec': 2700}, 300, sim=True))
        self.assertFalse(_retest_too_old({'state': 'CONFIRMED', 'signal_age_sec': 2700}, 300, sim=False))


class SkippedTooOldLogTest(unittest.TestCase):
    ROW = {'symbol': 'NSE:BEL-EQ', 'side': 'LONG', 'state': 'RETEST_READY', 'signal_age_sec': 2700,
           'entry': 419.5, 'stop': 416.4}

    def setUp(self):
        from server import order_engine
        order_engine._SKIPPED_OLD.update(day=None, seen=set())

    def test_logged_once_per_user_stock_side_and_day_with_the_facts_needed_to_judge_it(self):
        import io
        from contextlib import redirect_stdout
        from server.order_engine import _log_skipped_old
        out = io.StringIO()
        with redirect_stdout(out):
            from server.order_engine import _skip_already_logged
            self.assertFalse(_skip_already_logged(1, self.ROW, '2026-12-14'))
            self.assertTrue(_log_skipped_old(1, self.ROW, 300, 421.6, '2026-12-14'))
            self.assertTrue(_skip_already_logged(1, self.ROW, '2026-12-14'))
            self.assertFalse(_skip_already_logged(1, self.ROW, '2026-12-15'))
            self.assertFalse(_log_skipped_old(1, self.ROW, 300, 422.0, '2026-12-14'))        # same signal, next pass
            self.assertTrue(_log_skipped_old(2, self.ROW, 300, 421.6, '2026-12-14'))         # another user
            self.assertTrue(_log_skipped_old(1, {**self.ROW, 'side': 'SHORT'}, 300, 421.6, '2026-12-14'))
            self.assertTrue(_log_skipped_old(1, self.ROW, 300, 421.6, '2026-12-15'))         # a new day
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 4)
        for part in ('SKIPPED signal too old', 'user=1', 'NSE:BEL-EQ LONG', 'age 2700s (window 300s)',
                     'signal entry 419.5 stop 416.4', 'price now 421.6', '+0.50%'):
            self.assertIn(part, lines[0])

    def test_missing_price_does_not_break_the_line(self):
        import io
        from contextlib import redirect_stdout
        from server.order_engine import _log_skipped_old
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertTrue(_log_skipped_old(1, self.ROW, 300, None, '2026-12-14'))
        self.assertIn('price now None', out.getvalue())


if __name__ == '__main__':
    unittest.main()
