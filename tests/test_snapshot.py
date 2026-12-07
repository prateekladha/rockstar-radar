"""Engine-state snapshot serialize + state-to-state diff (radar/snapshot.py) — the exact-replay gate."""
import tempfile
import unittest
from datetime import date, datetime
from types import SimpleNamespace

from radar.snapshot import (DIFF_FIELDS, diff_snapshot, list_snapshots, read_snapshot,
                            serialize_state, write_snapshot)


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

    def test_write_accepts_a_date_day_and_round_trips(self):
        # Regression: the live tap passes journal.day (a date). snapshot_dir did `Path / day` which
        # raised TypeError on a date, silently (caught by the tap), so NO snapshot was ever written.
        snap = {'at': '2026-12-07T10:00:00', 'session': '2026-12-07', 'states': {}}
        with tempfile.TemporaryDirectory() as root:
            p = write_snapshot(root, date(2026, 12, 7), datetime(2026, 12, 7, 10, 0, 0), snap)
            self.assertTrue(p.exists())
            self.assertIn('2026-12-07', str(p))                 # date normalised to the ISO dir name
            # the gate reads by ISO STRING day -> must resolve to the same dir the date wrote to
            found = list_snapshots(root, '2026-12-07')
            self.assertEqual([x.name for x in found], ['100000.json'])
            self.assertEqual(read_snapshot(found[0]), snap)


if __name__ == '__main__':
    unittest.main()
