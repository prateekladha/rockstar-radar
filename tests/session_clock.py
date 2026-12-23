"""Pin the IST clock INSIDE the trading session for tests that confirm ORB tickets.

Confirm refuses an ORB ticket at/after the user's new-trade cutoff (default 14:30 IST, owner rule 2026-12-19). A test
about something else (a lost broker reply, a manual position, the decision log) must not start failing because the
suite happens to run in the afternoon: it confirms its ticket at 10:00 IST on today's date (before the ORB no-entry window that starts 10:30). Only `radar.utils.now_ist`
is pinned (the production check reads it at call time); every other clock is left alone. The cutoff refusal itself is
tested on purpose at 14:31 in tests/test_orb_true_retest.py."""
from unittest.mock import patch

import radar.utils as _ru

_REAL_NOW = _ru.now_ist


def session_now(hh=10, mm=0):
    return _REAL_NOW().replace(hour=hh, minute=mm, second=0, microsecond=0)


def in_session(fn=None, *, hh=10, mm=0):
    """Decorator (method or class): run with `radar.utils.now_ist` pinned to hh:mm IST today."""
    def wrap(f):
        return patch('radar.utils.now_ist', side_effect=lambda: session_now(hh, mm))(f)
    return wrap(fn) if fn is not None else wrap


def pin_in_session(testcase, hh=10, mm=0):
    """For setUp: pin the clock for the rest of the test (undone by addCleanup)."""
    p = patch('radar.utils.now_ist', side_effect=lambda: session_now(hh, mm))
    p.start()
    testcase.addCleanup(p.stop)
