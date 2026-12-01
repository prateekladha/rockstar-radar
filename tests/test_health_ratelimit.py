"""Regression: a rate-limit health marker must only block the scanner start if it was hit DURING today's
session. The old same-calendar-date check misread an overnight-UTC timestamp (which maps to the next IST
date) as 'today', so a stale brake from an after-market scanner roll blocked the next trading day's feed.
(2026-12-01 incident: u3's 19:06 UTC marker.)"""
import unittest
from datetime import date

from radar.health import rate_limit_active
from radar.utils import market_dt

SESSION_OPEN = market_dt(date(2026, 12, 1), '09:15')   # today's NSE open (IST)


def _h(at, rate_limited=True):
    return {'ok': not rate_limited, 'rate_limited': rate_limited, 'at': at}


class RateLimitActiveTest(unittest.TestCase):
    def test_overnight_utc_marker_is_stale(self):
        # THE BUG: 19:06 UTC on the prior day = 00:36 IST today → before today's open → stale.
        self.assertFalse(rate_limit_active(_h('2026-11-30T19:06:59.061555+00:00'), SESSION_OPEN))

    def test_prior_day_marker_is_stale(self):
        self.assertFalse(rate_limit_active(_h('2026-11-29T11:00:00+05:30'), SESSION_OPEN))

    def test_premarket_today_marker_is_stale(self):
        self.assertFalse(rate_limit_active(_h('2026-12-01T06:00:00+05:30'), SESSION_OPEN))

    def test_during_session_marker_blocks(self):
        # A genuine limit hit at 11:00 today → still a real block for the rest of the session.
        self.assertTrue(rate_limit_active(_h('2026-12-01T11:00:00+05:30'), SESSION_OPEN))

    def test_at_open_blocks(self):
        self.assertTrue(rate_limit_active(_h('2026-12-01T09:15:00+05:30'), SESSION_OPEN))

    def test_not_rate_limited_is_inactive(self):
        self.assertFalse(rate_limit_active(_h('2026-12-01T11:00:00+05:30', rate_limited=False), SESSION_OPEN))

    def test_missing_marker_is_inactive(self):
        self.assertFalse(rate_limit_active(None, SESSION_OPEN))

    def test_missing_timestamp_is_conservative(self):
        self.assertTrue(rate_limit_active({'rate_limited': True}, SESSION_OPEN))   # unknown → treat active


if __name__ == '__main__':
    unittest.main()
