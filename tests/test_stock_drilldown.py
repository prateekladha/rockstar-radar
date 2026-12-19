"""P3 per-stock drill-down: GET /api/stock-drilldown/{symbol} brings both strategies, the auto-trader's verdicts,
the engine's state changes (snapshots) and the orders together, with a plain "why no trade"."""
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server.models import AutoVerdict, Base, Household, Order, User
from server.routers import pipeline as pv

NOW = datetime(2026, 12, 16, 10, 40, tzinfo=IST)

ROW = {'symbol': 'NSE:BEL-EQ', 'state': 'CONFIRMED', 'side': 'LONG', 'orh': 420.0, 'orl': 416.0, 'rvol': 0.8,
       'reason': 'Breakout confirmed; waiting for the retest.', 'stale': False,
       'decision': {'blocked_by': 'rvol_below_watch', 'rvol': 0.8, 'rvol_thresholds': {'watch': 1.0},
                    'or_width_pct': 0.95, 'or_width_band': [0.3, 2.5], 'net_rr': None, 'min_rr': 1.5}}


class DrilldownTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='t@example.test', name='T'); self.db.add(self.u); self.db.commit()
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        replay = {'events': [{'time': '2026-12-16 09:30:01', 'state': 'CONFIRMED', 'note': 'broke the range'}],
                  'opening': {'high': 420.0, 'low': 416.0}}
        for p in (patch.object(pv, '_ist_now', return_value=NOW),
                  patch('server.scanners.radar_state', return_value={'all': [ROW]}),
                  patch('server.scanners.replay_state', return_value=replay),
                  patch('server.scanners.smc_state', return_value={'opportunities': []}),
                  patch('server.scanners.smc_debug', return_value={'rows': [{'symbol': 'NSE:BEL-EQ', 'score': 22, 'zone': 'EQUILIBRIUM',
                                                                             'candles': 150, 'order_blocks': 3, 'fresh_order_blocks': 1}]}),
                  patch('server.scanners.SCANNER_HOST', ''),
                  patch.dict('os.environ', {'RADAR_TICKSTORE_DIR': self.tmp.name}),
                  patch.object(pv, '_scanner_id_for', return_value='u1')):
            p.start(); self.addCleanup(p.stop)
        from radar.snapshot import write_snapshot
        for hh, mm, st in ((9, 20, 'WAIT_OR'), (9, 25, 'WAIT_OR'), (9, 35, 'CONFIRMED')):
            at = datetime(2026, 12, 16, hh, mm, tzinfo=IST)
            write_snapshot(self.tmp.name, '2026-12-16', at, {'at': at.isoformat(), 'states': {
                'NSE:BEL-EQ': {'state': st, 'side': 'LONG', 'reason': 'r'}}}, 'u1')

    def test_today_both_strategies_trail_and_why(self):
        self.db.add(AutoVerdict(user_id=self.u.id, day='2026-12-16', strategy='orb', symbol='BEL', side='LONG',
                                code='too_old', reason='Signal too old to trade.', updated_at=datetime(2026, 12, 16, 4, 5)))
        self.db.commit()
        out = pv.stock_drilldown('bel', day='', user=self.u, db=self.db)
        self.assertTrue(out['is_today'])
        self.assertEqual(out['orb']['row']['state'], 'CONFIRMED')
        self.assertEqual([t['state'] for t in out['trail']], ['WAIT_OR', 'CONFIRMED'])
        why = ' | '.join(out['why'])
        self.assertIn('relative volume never reached the watch level', why)
        self.assertIn('RVOL 0.8x (watch 1.0)', why)
        self.assertIn('ORB auto-trader: Signal too old', why)
        self.assertIn('SMC: score 22 (needs 35)', why)
        srcs = [r['source'] for r in out['timeline']]
        self.assertEqual(srcs, ['STATE', 'ORB', 'STATE', 'AUTO ORB'])       # 09:20 state, 09:30 event, 09:35 state+verdict
        self.assertEqual(out['timeline'][3]['at'], '2026-12-16 09:35:00')   # verdict time shown in IST

    def test_an_earlier_day_uses_snapshots_verdicts_and_orders_only(self):
        self.db.add(Order(user_id=self.u.id, symbol='NSE:BEL-EQ', side='LONG', qty=10, entry=419.5, stop=416.4,
                          status='closed', source='auto', created_at=datetime(2026, 12, 15, 4, 50)))
        self.db.commit()
        with patch('server.scanners.radar_state') as never:
            out = pv.stock_drilldown('BEL', day='2026-12-15', user=self.u, db=self.db)
        never.assert_not_called()
        self.assertFalse(out['is_today'])
        self.assertEqual(len(out['orders']), 1)
        self.assertIsNone(out['orb']['row'])
        self.assertTrue(out['notes'])

    def test_why_no_trade_pure(self):
        lines = pv.why_no_trade({'state': 'RETEST_READY', 'entry': 101.0, 'decision': {'blocked_by': None}},
                                {'score': 48, 'zone': 'DISCOUNT', 'trade': None}, None, [], [])
        self.assertIn('ORB: a tradeable retest at 101.0.', lines)
        self.assertTrue(any('no trade plan' in x for x in lines))
        lines = pv.why_no_trade(None, None, {'candles': 40}, [], [])
        self.assertTrue(any('warming up (40 of 101' in x for x in lines))

    def test_internal_trail_endpoint_checks_the_token(self):
        from types import SimpleNamespace
        req = SimpleNamespace(headers={'X-Internal-Token': 'wrong'})
        with patch('server.scanners.INTERNAL_TOKEN', 'secret'):
            res = pv.internal_state_trail(self.u.id, 'NSE:BEL-EQ', '2026-12-16', req, self.db)
            self.assertEqual(res.status_code, 403)
            req.headers['X-Internal-Token'] = 'secret'
            self.assertEqual(len(pv.internal_state_trail(self.u.id, 'NSE:BEL-EQ', '2026-12-16', req, self.db)['trail']), 2)


if __name__ == '__main__':
    unittest.main()
