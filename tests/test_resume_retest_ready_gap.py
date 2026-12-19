"""Integration review (final B, 2026-12-19): a stock that was RETEST_READY when the scanner went down must have the
bars it missed during the downtime judged from their official candles after the restart - as live judges every
bar after the retest (`_standing_retest_bar`). A runaway during the downtime withdraws the setup (EXPIRED), a close
back through the stop retracts it (RETRACTED), and the order engine then cancels the resting ORB limit (owner's
rule: withdraw when the setup dies). A quiet downtime changes nothing."""
import unittest
from datetime import timedelta
from unittest.mock import patch

from radar.models import Candle
from radar.resume import _SETUP_OVER, _mark_gap_for_reconcile
from server import order_engine as oe
from server.models import Order
from tests.test_orb_retest_invalidation import BRK, COLLAPSE, OR, QUIET, RETEST, RUNAWAY, T, feed, mk
from tests import test_orb_true_retest as _tr

OCFG = _tr.OCFG

CRASH = T(9, 30) + timedelta(seconds=1)          # last logged tick: the 09:30 bar was in progress
RESTART = T(9, 46)


def crashed_retest_ready(mode='BACKTEST'):
    e = mk(mode=mode)
    feed(e, [OR, BRK, RETEST], tick=True)          # 09:15 range, 09:20 breakout, 09:25 retest -> RETEST_READY
    assert e.states['X'].state == 'RETEST_READY'
    return e


def official(e, at, bar, observed):
    o, h, l, c, v = bar
    e.ingest_closed_bar('X', Candle(at, o, h, l, c, v), observed_at=observed)


def row(st):
    return {'symbol': 'NSE:AAA-EQ', 'state': st.state, 'side': st.confirmed_side, 'entry': st.entry, 'stop': st.stop,
            'target': st.target, 'price': 100.9, 'turnover_cr': 900, 'signal_age_sec': 20, 'source': 'AUTO',
            'provisional': False, 'reason': st.reason}


class RetestReadyGapIsReconciled(unittest.TestCase):
    setUp = _tr.OrderEngineDb.setUp            # the paper DB + mocked radar of the ORB limit tests (not their tests)
    _pending = _tr.OrderEngineDb._pending

    def _resume(self, gap_bars, mode='BACKTEST'):
        e = crashed_retest_ready(mode)
        marked = _mark_gap_for_reconcile(e, CRASH, RESTART, include_open=True)
        self.assertGreaterEqual(marked, 3)                              # 09:30, 09:35, 09:40 (+ the open 09:45)
        self.assertTrue(e.pending_reconcile('X'))                       # so the reconcile loop fetches them
        t = T(9, 30)
        for bar in gap_bars:                                            # the official candles, oldest first
            official(e, t, bar, RESTART + timedelta(seconds=20))
            t += timedelta(minutes=5)
        return e.states['X']

    def test_retest_ready_is_not_a_finished_setup(self):
        self.assertNotIn('RETEST_READY', _SETUP_OVER)

    def test_runaway_during_the_downtime_expires_it_and_the_paper_limit_is_withdrawn(self):
        for mode in ('BACKTEST', 'LIVE'):
            st = self._resume([QUIET, RUNAWAY, QUIET], mode)
            self.assertEqual(st.state, 'EXPIRED', mode)
            self.assertIsNone(st.entry)
        o = self._pending()
        self.rows = [row(st)]
        self.assertEqual(oe._withdraw_orb_limits(self.db, OCFG), 1)
        self.db.expire_all()
        self.assertEqual((o.status, o.exit_reason), ('cancelled', 'withdrawn'))

    def test_reversal_during_the_downtime_retracts_it_and_the_live_limit_is_cancelled_at_the_broker(self):
        st = self._resume([COLLAPSE])
        self.assertEqual(st.state, 'RETRACTED')
        o = self._pending(mode='live', broker_id='B1')
        self.rows = [row(st)]
        with patch.object(oe, '_live_creds', return_value=('A', 'T')), patch.object(oe, '_cancel_live_entry') as c:
            self.assertEqual(oe._withdraw_orb_limits(self.db, OCFG), 1)
        c.assert_called_once()

    def test_a_quiet_downtime_keeps_the_setup_and_the_limit(self):
        st = self._resume([QUIET, QUIET, QUIET])
        self.assertEqual((st.state, st.entry), ('RETEST_READY', 100.7))
        o = self._pending()
        self.rows = [row(st)]
        self.assertEqual(oe._withdraw_orb_limits(self.db, OCFG), 0)
        self.db.expire_all()
        self.assertEqual(o.status, 'pending')
