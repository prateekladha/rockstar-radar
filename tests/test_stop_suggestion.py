"""The new-order form's suggested stop: the platform's default-stop rule (0.5 x daily ATR, 1% fallback)."""
import json
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.db import Base
from server.models import SwingBars, User
from server.routers import trading as tr


class StopSuggestionTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()

    def test_atr_known_long_and_short(self):
        bars = [[f'2026-11-{d:02d}', 100.0, 102.0, 98.0, 100.0, 1000] for d in range(1, 16)]   # TR 4 -> ATR 4%
        self.db.add(SwingBars(symbol='NSE:ABC-EQ', bars=json.dumps(bars))); self.db.commit()
        r = tr.stop_suggestion('ABC', 'LONG', 200.0, self.user, self.db)
        self.assertEqual(r['pct'], 2.0)
        self.assertAlmostEqual(r['stop'], 196.0, places=2)
        r = tr.stop_suggestion('NSE:ABC-EQ', 'SHORT', 200.0, self.user, self.db)
        self.assertAlmostEqual(r['stop'], 204.0, places=2)

    def test_atr_unknown_falls_back_to_one_percent(self):
        r = tr.stop_suggestion('XYZ', 'LONG', 500.0, self.user, self.db)
        self.assertEqual(r['pct'], 1.0)
        self.assertIsNone(r['atr_pct'])
        self.assertAlmostEqual(r['stop'], 495.0, places=2)

    def test_no_entry_gives_the_percent_only(self):
        r = tr.stop_suggestion('XYZ', 'LONG', None, self.user, self.db)
        self.assertNotIn('stop', r)
        self.assertEqual(r['pct'], 1.0)


if __name__ == '__main__':
    unittest.main()


class WrongSideRefusedTest(unittest.TestCase):
    """The order route refuses a stop or target on the wrong side of the entry (the form blocks it too)."""

    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='paper', household_id=1)
        self.db.add(self.user); self.db.commit()

    def _post(self, **body):
        import asyncio
        from unittest.mock import AsyncMock, Mock
        req = Mock(); req.json = AsyncMock(return_value={'symbol': 'NSE:X-EQ', 'qty': 1, **body})
        return asyncio.run(tr.place_order(req, self.user, self.db))

    def _err(self, r):
        return json.loads(r.body)['error'] if getattr(r, 'status_code', 200) == 400 else None

    def test_long_with_stop_above_entry_is_refused(self):
        self.assertIn('stop must be below', self._err(self._post(side='LONG', entry=1000, stop=1005)) or '')

    def test_short_with_a_longs_stop_is_refused(self):
        self.assertIn('stop must be above', self._err(self._post(side='SHORT', entry=1000, stop=991)) or '')

    def test_target_on_the_wrong_side_is_refused(self):
        self.assertIn('target must be above', self._err(self._post(side='LONG', entry=1000, stop=990, target=995)) or '')
