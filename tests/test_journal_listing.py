"""The journal is fully server-driven: the 'Tradeable only' view, the sort (time-desc default or
score), and pagination are all applied in the DB. A page of the tradeable view must be a full page
of tradeable rows — never N-of-page_size left after a browser-side filter (the old bug)."""
import types
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import now_ist
from server.db import Base
from server.models import SignalLog
from server.routers.insights import journal


class JournalListingTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, future=True)()
        self.day = now_ist().date().isoformat()
        # 4 tradeable (CONFIRMED/RETEST_READY) + 3 non-tradeable rows, interleaved, varied scores.
        rows = [('CONFIRMED', 90), ('READY', 95), ('RETEST_READY', 60), ('BREAKOUT_PENDING', 99),
                ('CONFIRMED', 70), ('WATCH', 50), ('RETEST_READY', 80)]
        for i, (st, sc) in enumerate(rows):
            self.db.add(SignalLog(user_id=1, day=self.day, symbol=f'NSE:SYM{i}-EQ',
                                  side='LONG', state=st, score=sc))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _call(self, **kw):
        base = dict(user=types.SimpleNamespace(id=1), db=self.db, day=self.day, q='', side='',
                    view='all', sort='time', page=1, page_size=50)
        base.update(kw)
        return journal(**base)

    def test_tradeable_view_counts_only_tradeable(self):
        out = self._call(view='tradeable')
        self.assertEqual(out['total'], 4)                 # only CONFIRMED/RETEST_READY
        self.assertEqual(len(out['items']), 4)
        self.assertTrue(all(r['state'] in ('CONFIRMED', 'RETEST_READY') for r in out['items']))

    def test_tradeable_page_is_full_not_sparse(self):
        # The old bug: fetch 25, filter to tradeable in JS -> a near-empty page. Now page 1 of the
        # tradeable view with page_size 2 returns exactly 2 tradeable rows and total=3 (2 pages).
        out = self._call(view='tradeable', page=1, page_size=2)
        self.assertEqual(len(out['items']), 2)
        self.assertEqual(out['total'], 4)
        self.assertEqual(out['pages'], 2)
        self.assertTrue(all(r['state'] in ('CONFIRMED', 'RETEST_READY') for r in out['items']))

    def test_all_view_counts_everything(self):
        self.assertEqual(self._call(view='all')['total'], 7)

    def test_sort_by_score_desc(self):
        scores = [r['score'] for r in self._call(view='all', sort='score')['items']]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_default_sort_is_time_desc(self):
        # Newest row (highest id, inserted last) comes first by default.
        items = self._call(view='all', sort='time')['items']
        ids = [r['id'] for r in items]
        self.assertEqual(ids, sorted(ids, reverse=True))

    def test_unknown_sort_falls_back_to_default(self):
        items = self._call(view='all', sort='bogus; DROP TABLE')['items']
        ids = [r['id'] for r in items]
        self.assertEqual(ids, sorted(ids, reverse=True))   # treated as the time default, no crash

    def test_via_defaults_to_orb(self):
        self.assertTrue(all(r['via'] == 'ORB' for r in self._call(view='all')['items']))


if __name__ == '__main__':
    unittest.main()
