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

    def test_order_level_behaviours_are_now_per_user(self):
        # These two moved from global-only to per-user (read from settings.data by the order engine).
        for k in ('max_trades_per_symbol', 'smc_block_reentry_after_stop'):
            self.assertIn(k, USER_EDITABLE)
        self.assertEqual(validate_config_patch({'max_trades_per_symbol': 3}, allowed_keys=USER_EDITABLE),
                         {'max_trades_per_symbol': 3})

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
