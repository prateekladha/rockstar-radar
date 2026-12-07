"""Regression guard for the snapshot-tap scope bug.

The OR-anchoring scan loop runs inside `reconcile_history`, but the P2 snapshot-tap
block referenced `_snap_on` / `_snap_last` / `_snap_every` / `_snap_dir`, which were
defined in `run_live` — a DIFFERENT function. That reference sits before the loop's
`try`, so it raised NameError on the first iteration and silently killed the
`history-candle-reconciliation` daemon thread. Effect in prod: no symbol ever anchored
its opening range -> zero ORB opportunities, every session, while the WS tick thread
kept running so everything looked healthy.

This test drives exactly one iteration of the loop (the session-rollover guard returns
immediately because the engine's session is not today) and asserts it returns cleanly
instead of raising NameError.
"""
import unittest
from datetime import date

from radar.models import Instrument
from radar.engine import RadarEngine
from radar.service import reconcile_history
from radar.utils import load_config


class _Lim:
    daily = 0
    per_day = 5000


class _Adapter:
    limit = _Lim()


class _Journal:
    day = date(2000, 1, 1)


class ReconcileHistoryScopeTest(unittest.TestCase):
    def test_loop_body_has_no_out_of_scope_names(self):
        cfg = dict(load_config(), use_one_minute_candles=False)
        inst = Instrument('NSE:TEST-EQ', 'Test', 120, 1.8, 1000, [1016, 1035], [975, 990])
        # session in the far past -> the session-rollover guard returns on the first
        # iteration, but ONLY after the snapshot-tap block at the top of the loop has run.
        e = RadarEngine([inst], cfg, date(2000, 1, 1), mode='LIVE')
        # Must return cleanly. With the scope bug this raised NameError('_snap_on').
        reconcile_history(_Adapter(), e, _Journal(), '')


if __name__ == '__main__':
    unittest.main()
