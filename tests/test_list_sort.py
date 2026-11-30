"""Server-side sort for the DB list pages (Trades order history) is whitelist-driven through the
shared listing helper: a client sort key maps to ORDER BY columns, and an unknown key falls back to
the default (newest-first) instead of erroring or letting a column name through."""
import unittest
from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.db import Base
from server.listing import apply_sort
from server.models import Order
from server.routers.trading import _ORDERS_SORT


class OrdersSortTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, future=True)()
        base = datetime(2026, 11, 30, 10, 0, 0)
        # (created_at offset, pnl, result_r)
        for i, (dt, pnl, rr) in enumerate([
                (0, -100.0, -1.0), (1, 500.0, 2.5), (2, 50.0, 0.4)]):
            self.db.add(Order(user_id=1, created_at=base + timedelta(minutes=dt), pnl=pnl, result_r=rr))
        self.db.commit()

    def tearDown(self):
        self.db.close(); self.engine.dispose()

    def _sorted(self, key, col):
        q = apply_sort(self.db.query(Order), key, _ORDERS_SORT, 'time')
        return [getattr(o, col) for o in q.all()]

    def test_time_desc_is_default(self):
        ca = self._sorted('time', 'created_at')
        self.assertEqual(ca, sorted(ca, reverse=True))

    def test_sort_by_pnl_desc(self):
        self.assertEqual(self._sorted('pnl', 'pnl'), [500.0, 50.0, -100.0])

    def test_sort_by_rr_desc(self):
        self.assertEqual(self._sorted('rr', 'result_r'), [2.5, 0.4, -1.0])

    def test_unknown_key_falls_back_to_time(self):
        ca = self._sorted('pnl); DROP TABLE orders;--', 'created_at')
        self.assertEqual(ca, sorted(ca, reverse=True))   # default (time), no injection, no crash


if __name__ == '__main__':
    unittest.main()
