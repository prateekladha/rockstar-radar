"""Per-user settings expose/accept only USER_EDITABLE, so the UI can't silently no-op a global-only
key. validate_config_patch(allowed_keys=USER_EDITABLE) rejects global keys; the global writer (no
allowed_keys) still accepts them."""
import unittest

from radar.control import USER_EDITABLE, EDITABLE_CONFIG, validate_config_patch, ControlError


class UserEditableTest(unittest.TestCase):
    def test_subset_of_editable(self):
        self.assertTrue(USER_EDITABLE <= set(EDITABLE_CONFIG))     # every per-user key has type metadata

    def test_per_user_accepts_per_user_key(self):
        self.assertEqual(validate_config_patch({'risk_pct': 1.5}, allowed_keys=USER_EDITABLE),
                         {'risk_pct': 1.5})

    def test_per_user_rejects_global_only_key(self):
        # orb_stop_mode is engine-global — a per-user set must be refused, not silently ignored.
        with self.assertRaises(ControlError):
            validate_config_patch({'orb_stop_mode': 'structure'}, allowed_keys=USER_EDITABLE)
        with self.assertRaises(ControlError):
            validate_config_patch({'paper_slippage_bps': 3}, allowed_keys=USER_EDITABLE)

    def test_exactly_fifteen_user_settings_and_strategy_constants_are_not_among_them(self):
        from radar.control import USER_SETTINGS
        self.assertEqual(len(USER_SETTINGS), 15)   # 11 intraday + two-way sync (2) + swing_share_pct + swing_exec_mode
        for k in ('max_trades_per_symbol', 'smc_block_reentry_after_stop', 'smc_enforce_min_rr'):
            self.assertNotIn(k, USER_EDITABLE)
            with self.assertRaises(ControlError):
                validate_config_patch({k: 1}, allowed_keys=USER_EDITABLE)

    def test_engine_ignores_strategy_constants_frozen_in_an_old_row(self):
        from radar.control import user_settings
        row = {'capital_inr': 196000, 'orb_capital_frac': 0.4, 'capital_split_enabled': True,
               'smc_enforce_min_rr': False, 'max_extension_pct': 0.45, 'sim_speed': 10, 'square_off_time': ''}
        self.assertEqual(user_settings(row), {'capital_inr': 196000, 'sim_speed': 10})

    def test_kill_switch_cannot_be_switched_off_and_times_must_be_padded(self):
        with self.assertRaises(ControlError):
            validate_config_patch({'daily_max_loss_pct': 0}, allowed_keys=USER_EDITABLE)
        with self.assertRaises(ControlError):
            validate_config_patch({'square_off_time': '9:30'}, allowed_keys=USER_EDITABLE)   # sorts after "15:00"
        self.assertEqual(validate_config_patch({'square_off_time': '15:10'}, allowed_keys=USER_EDITABLE),
                         {'square_off_time': '15:10'})

    def test_global_writer_still_accepts_global_key(self):
        # No allowed_keys → full EDITABLE_CONFIG (the global config writer path).
        self.assertEqual(validate_config_patch({'orb_stop_mode': 'structure'}), {'orb_stop_mode': 'structure'})

    def test_unknown_key_rejected_either_way(self):
        with self.assertRaises(ControlError):
            validate_config_patch({'not_a_real_key': 1}, allowed_keys=USER_EDITABLE)
        with self.assertRaises(ControlError):
            validate_config_patch({'not_a_real_key': 1})


if __name__ == '__main__':
    unittest.main()


class MultiChoicePatchTest(unittest.TestCase):
    """Regression: a 'choice'/'enum' key must not clobber the allowed-key set for the keys after it
    (the settings page sends orb_exec_mode then smc_exec_mode in one PATCH)."""
    def test_two_choice_keys_then_others_in_one_patch(self):
        from radar.control import USER_EDITABLE, validate_config_patch
        out = validate_config_patch({'orb_exec_mode': 'auto', 'smc_exec_mode': 'manual',
                                     'max_broker_capital_pct': 50, 'max_concurrent_positions': 2},
                                    allowed_keys=USER_EDITABLE)
        self.assertEqual((out['orb_exec_mode'], out['smc_exec_mode']), ('auto', 'manual'))

    def test_swing_settings_validate(self):
        from radar.control import ControlError, USER_EDITABLE, validate_config_patch
        self.assertEqual(validate_config_patch({'swing_share_pct': '40', 'swing_exec_mode': 'semi'},
                                               allowed_keys=USER_EDITABLE),
                         {'swing_share_pct': 40.0, 'swing_exec_mode': 'semi'})
        for bad in ({'swing_exec_mode': 'AUTO'}, {'swing_exec_mode': 'live'}, {'swing_share_pct': -1},
                    {'swing_share_pct': 101}, {'swing_share_pct': 'lots'}, {'swing_capital_inr': 1000000}):
            with self.assertRaises(ControlError):
                validate_config_patch(bad, allowed_keys=USER_EDITABLE)

    def test_swing_defaults_are_off_with_no_share_and_no_separate_capital(self):
        from radar.utils import load_config
        cfg = load_config()
        self.assertEqual((cfg['swing_exec_mode'], cfg['swing_share_pct']), ('manual', 0))
        self.assertNotIn('swing_capital_inr', cfg)                          # ONE account, ONE capital

    def test_bad_choice_still_rejected(self):
        from radar.control import ControlError, USER_EDITABLE, validate_config_patch
        with self.assertRaises(ControlError):
            validate_config_patch({'orb_exec_mode': 'yolo'}, allowed_keys=USER_EDITABLE)
