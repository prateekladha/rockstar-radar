"""The journal records both ORB and SMC opportunities, each tagged with its origin ('strategy' -> the
'via' column). An ORB and an SMC signal on the same symbol/side are kept as separate rows, and only
high-conviction SMC setups with a real trade plan are journaled."""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import now_ist
from server.db import Base
from server.journaling import _smc_journal_rows, record_opportunities, SMC_JOURNAL_MIN_SCORE
from server.models import SignalLog


class JournalStrategyTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, future=True)()
        self.day = now_ist().date().isoformat()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _rows(self):
        return self.db.query(SignalLog).all()

    def test_strategy_tag_is_stored(self):
        record_opportunities(self.db, 1, {'all': [
            {'symbol': 'NSE:X-EQ', 'side': 'LONG', 'state': 'CONFIRMED', 'score': 80}]}, strategy='SMC')
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].strategy, 'SMC')

    def test_orb_defaults_to_orb(self):
        record_opportunities(self.db, 1, {'all': [
            {'symbol': 'NSE:X-EQ', 'side': 'LONG', 'state': 'RETEST_READY', 'score': 80}]})
        self.assertEqual(self._rows()[0].strategy, 'ORB')

    def test_orb_and_smc_same_symbol_are_separate_rows(self):
        sig = {'symbol': 'NSE:X-EQ', 'side': 'LONG', 'state': 'CONFIRMED', 'score': 80}
        record_opportunities(self.db, 1, {'all': [sig]}, strategy='ORB')
        record_opportunities(self.db, 1, {'all': [sig]}, strategy='SMC')
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r.strategy for r in rows}, {'ORB', 'SMC'})

    def test_smc_row_mapping_filters_and_shapes(self):
        smc = {'opportunities': [
            {'symbol': 'NSE:A-EQ', 'score': 85, 'note': 'discount OB',
             'trade': {'side': 'LONG', 'entry': 100, 'stop': 95, 'target': 115, 'rr': 3.0}},
            {'symbol': 'NSE:B-EQ', 'score': 50,    # below threshold -> dropped
             'trade': {'side': 'SHORT', 'entry': 200, 'stop': 205, 'target': 180, 'rr': 4.0}},
            {'symbol': 'NSE:C-EQ', 'score': 90, 'trade': {}},   # no side -> dropped
        ]}
        rows = _smc_journal_rows(smc)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r['symbol'], r['side'], r['state'], r['score']), ('NSE:A-EQ', 'LONG', 'CONFIRMED', 85))
        self.assertEqual((r['entry'], r['stop'], r['target'], r['net_rr']), (100, 95, 115, 3.0))

    def test_threshold_constant_is_respected(self):
        at = {'opportunities': [{'symbol': 'NSE:A-EQ', 'score': SMC_JOURNAL_MIN_SCORE,
                                 'trade': {'side': 'LONG', 'entry': 1, 'stop': 0.5, 'target': 2, 'rr': 2}}]}
        below = {'opportunities': [{'symbol': 'NSE:A-EQ', 'score': SMC_JOURNAL_MIN_SCORE - 1,
                                    'trade': {'side': 'LONG', 'entry': 1, 'stop': 0.5, 'target': 2, 'rr': 2}}]}
        self.assertEqual(len(_smc_journal_rows(at)), 1)
        self.assertEqual(len(_smc_journal_rows(below)), 0)


if __name__ == '__main__':
    unittest.main()
