"""Account-level safety net — the pure kill-switch / portfolio-cap decision (order_engine._account_decision).
Every limit is OFF at 0/False; flatten fires ONLY on a daily-loss breach."""
import unittest
from datetime import date, datetime

from server.order_engine import _account_decision, _ist_date


def D(**kw):
    base = dict(halted=False, day_pnl=0.0, capital=100000.0, loss_pct=0.0, open_count=0,
                max_concurrent=0, opened_today=0, max_trades=0, recent_pnls=[], pause_after=0)
    base.update(kw)
    return _account_decision(**base)


class AccountGateTest(unittest.TestCase):
    def test_all_off_never_blocks(self):
        self.assertEqual(D(day_pnl=-99999, open_count=50, opened_today=99), (False, '', False))

    def test_manual_halt_blocks_no_flatten(self):
        blk, reason, flat = D(halted=True)
        self.assertTrue(blk) and self.assertFalse(flat)
        self.assertIn('halt', reason.lower())

    def test_daily_loss_breach_blocks_and_flattens(self):
        blk, reason, flat = D(loss_pct=3.0, capital=100000, day_pnl=-3001)   # < -3% of 1L
        self.assertTrue(blk)
        self.assertTrue(flat)
        self.assertIn('loss', reason.lower())

    def test_within_daily_loss_does_not_block(self):
        self.assertEqual(D(loss_pct=3.0, capital=100000, day_pnl=-2999), (False, '', False))

    def test_max_concurrent(self):
        self.assertEqual(D(max_concurrent=2, open_count=2)[0], True)
        self.assertEqual(D(max_concurrent=2, open_count=1)[0], False)

    def test_max_trades_per_day(self):
        self.assertEqual(D(max_trades=5, opened_today=5)[0], True)
        self.assertEqual(D(max_trades=5, opened_today=4)[0], False)

    def test_consecutive_losers_pause(self):
        self.assertTrue(D(pause_after=2, recent_pnls=[10, -5, -8])[0])      # last 2 are losers
        self.assertFalse(D(pause_after=2, recent_pnls=[-5, 10])[0])          # last 2 not all losers
        self.assertFalse(D(pause_after=2, recent_pnls=[-5])[0])              # not enough history

    def test_loss_breach_takes_priority_and_is_the_flatten_one(self):
        # loss breach + concurrent both tripped -> loss wins (flatten True)
        blk, reason, flat = D(loss_pct=2, capital=100000, day_pnl=-5000, max_concurrent=1, open_count=5)
        self.assertTrue(flat)
        self.assertIn('loss', reason.lower())


class IstDateTest(unittest.TestCase):
    """Regression: _ist_date used `_tz`/`IST` without importing them in its own scope, so it raised
    NameError every order-engine tick -> no paper position got its stop/target evaluated and nothing
    auto-closed (e.g. a SHORT at target stayed open). _day_pnl/_account_gate call it every tick."""

    def test_converts_naive_utc_to_ist_date_no_nameerror(self):
        # 03:45 UTC on 2026-12-07 == 09:15 IST same day.
        self.assertEqual(_ist_date(datetime(2026, 12, 7, 3, 45)), date(2026, 12, 7))
        # 20:00 UTC on 2026-12-06 == 01:30 IST on 2026-12-07 (date rolls forward).
        self.assertEqual(_ist_date(datetime(2026, 12, 6, 20, 0)), date(2026, 12, 7))
        self.assertIsNone(_ist_date(None))


if __name__ == '__main__':
    unittest.main()
