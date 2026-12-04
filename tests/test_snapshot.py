"""Engine-state snapshot serialize + state-to-state diff (radar/snapshot.py) — the exact-replay gate."""
import unittest
from datetime import datetime
from types import SimpleNamespace

from radar.snapshot import DIFF_FIELDS, diff_snapshot, serialize_state


def _state(**kw):
    base = dict(state='WAIT_OR', side='', score=0, confirmed_side='', entry=None, stop=None,
                target=None, net_rr=None, confirmed_at=None, opening=None)
    base.update(kw)
    return SimpleNamespace(**base)


class SnapshotTest(unittest.TestCase):
    def test_serialize_rounds_and_extracts(self):
        op = SimpleNamespace(high=274.9100000000001, low=270.12, open=272.0)
        st = _state(state='RETEST_READY', side='LONG', confirmed_side='LONG', entry=273.0,
                    stop=270.1, target=279.0, net_rr=2.03, opening=op,
                    confirmed_at=datetime(2026, 12, 3, 9, 30))
        d = serialize_state(st)
        self.assertEqual(d['state'], 'RETEST_READY')
        self.assertEqual(d['or_high'], 274.91)        # rounded (no float dust)
        self.assertEqual(d['entry'], 273.0)
        self.assertTrue(d['confirmed_at'].startswith('2026-12-03T09:30'))

    def test_diff_clean_when_identical(self):
        a = {'NSE:X-EQ': serialize_state(_state(state='CONFIRMED', side='LONG', entry=100.0, stop=98.0))}
        rep = diff_snapshot(a, dict(a))
        self.assertTrue(rep['clean'])
        self.assertEqual(rep['exact'], 1)
        self.assertEqual(rep['match_ratio'], 1.0)

    def test_diff_flags_field_mismatch(self):
        live = {'NSE:X-EQ': serialize_state(_state(state='BREAKOUT_PENDING'))}
        replay = {'NSE:X-EQ': serialize_state(_state(state='CONFIRMED'))}
        rep = diff_snapshot(replay, live)
        self.assertFalse(rep['clean'])
        self.assertEqual(rep['diffs'][0]['fields']['state'], ['CONFIRMED', 'BREAKOUT_PENDING'])

    def test_diff_flags_missing_symbol(self):
        rep = diff_snapshot({'NSE:A-EQ': serialize_state(_state())}, {})
        self.assertEqual(rep['diffs'][0]['missing_in'], 'snapshot')

    def test_state_is_a_diff_field(self):
        self.assertIn('state', DIFF_FIELDS)


if __name__ == '__main__':
    unittest.main()
