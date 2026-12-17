"""P3: the pipeline-health view and the per-stock day view."""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server.models import AutoVerdict, Base, EngineLease, Household, Order, User
from server.routers import pipeline as pv

NOW = datetime(2026, 12, 16, 10, 40, tzinfo=IST)          # a Wednesday, market open


def radar(**kw):
    rows = [{'symbol': f'NSE:S{i}-EQ', 'state': 'WATCH'} for i in range(99)]
    rows.append({'symbol': 'NSE:BEL-EQ', 'state': 'RETEST_READY', 'side': 'LONG', 'entry': 419.5, 'stop': 416.4,
                 'decision': {'why': 'retest held'}})
    return {'data_mode': 'live', 'monitored': 100, 'received_ticks': 100, 'anchors_ready': 100, 'all': rows, **kw}


class PipelineViewTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='t@example.test', name='T'); self.db.add(self.u); self.db.commit()
        self.state = radar()
        for p in (patch.object(pv, '_ist_now', return_value=NOW),
                  patch('server.scanners.radar_state', side_effect=lambda db, u: self.state),
                  patch('server.scanners._own_broker', return_value=None)):
            p.start(); self.addCleanup(p.stop)

    def health(self):
        out = pv.pipeline_health(user=self.u, db=self.db)
        return out, {i['key']: i for i in out['items']}

    def test_all_well(self):
        self.db.add(EngineLease(name='order-engine', holder='order-engine-abc:1',
                                expires_at=datetime.utcnow() + timedelta(seconds=30)))
        self.db.add(AutoVerdict(user_id=self.u.id, day='2026-12-16', strategy='orb', symbol='BEL', side='LONG',
                                code='placed', reason='Trade placed.'))
        self.db.add(AutoVerdict(user_id=self.u.id, day='2026-12-16', strategy='smc', symbol='ITC', side='LONG',
                                code='reward_risk', reason='low'))
        self.db.commit()
        out, it = self.health()
        self.assertTrue(out['market_open'])
        self.assertEqual(it['feed']['status'], 'ok'); self.assertEqual(it['ranges']['status'], 'ok')
        self.assertEqual(it['engine']['status'], 'ok'); self.assertIn('its own pod', it['engine']['text'])
        self.assertIn('2 setups judged today, 1 traded', it['decisions']['text'])
        self.assertIn('reward-to-risk too low 1', it['decisions']['text'])
        self.assertEqual(it['broker']['status'], 'warn')            # no broker connected in this test
        self.assertEqual(out['status'], 'warn')

    def test_problems_are_called_out(self):
        self.state = radar(anchors_ready=0, received_ticks=40)
        out, it = self.health()
        self.assertEqual(it['engine']['status'], 'bad')             # no lease during market hours
        self.assertEqual(it['ranges']['status'], 'bad')
        self.assertEqual(it['feed']['status'], 'warn')
        self.assertEqual(out['status'], 'bad')
        self.state = {'data_mode': 'offline', 'reason': 'Scanner is starting.'}
        _, it = self.health()
        self.assertEqual(it['feed']['status'], 'bad'); self.assertIn('starting', it['feed']['text'])

    def test_a_scanner_error_never_breaks_the_view(self):
        with patch('server.scanners.radar_state', side_effect=RuntimeError('boom')):
            out = pv.pipeline_health(user=self.u, db=self.db)
        self.assertEqual(out['status'], 'bad')

    def test_stock_day_brings_radar_verdicts_and_todays_orders_together(self):
        self.db.add(AutoVerdict(user_id=self.u.id, day='2026-12-16', strategy='orb', symbol='BEL', side='LONG',
                                code='placed', reason='Trade placed.'))
        self.db.add(Order(user_id=self.u.id, symbol='NSE:BEL-EQ', side='LONG', qty=10, entry=419.5, stop=416.4,
                          status='open', source='auto', created_at=datetime(2026, 12, 16, 4, 50)))   # 10:20 IST
        self.db.add(Order(user_id=self.u.id, symbol='NSE:BEL-EQ', side='LONG', qty=10, entry=410.0, stop=405.0,
                          status='closed', source='auto', created_at=datetime(2026, 12, 15, 4, 50)))  # yesterday
        self.db.add(Order(user_id=self.u.id, symbol='NSE:ITC-EQ', side='LONG', qty=10, entry=400.0, stop=396.0,
                          status='open', source='auto', created_at=datetime(2026, 12, 16, 4, 50)))
        self.db.commit()
        out = pv.stock_day('NSE:BEL-EQ', user=self.u, db=self.db)
        self.assertEqual(out['symbol'], 'BEL')
        self.assertEqual(out['radar']['state'], 'RETEST_READY')
        self.assertEqual(out['radar']['decision'], {'why': 'retest held'})
        self.assertEqual([v['code'] for v in out['verdicts']], ['placed'])
        self.assertEqual([o['entry'] for o in out['orders']], [419.5])



class TicketSizingTest(PipelineViewTest):
    def test_each_ticket_is_sized_for_the_user_and_a_bad_row_never_keeps_the_scanner_default(self):
        from server import scanners
        state = {'all': [{'symbol': 'NSE:A-EQ', 'entry': 'x', 'stop': 98.0, 'qty': 7},
                         {'symbol': 'NSE:B-EQ', 'entry': 100.0, 'stop': 98.0, 'qty': 7},
                         {'symbol': 'NSE:C-EQ', 'entry': None, 'stop': None, 'qty': 7}]}
        with patch('server.order_engine._trading_capital', return_value=100000.0), \
             patch('server.order_engine._effective_capital', side_effect=lambda db, u, base, s, c: base), \
             patch('radar.control.user_settings', return_value={'risk_pct': 1.0}):
            out = scanners._with_user_sizing(self.db, self.u, state)['all']
        self.assertEqual([r['qty'] for r in out], [None, 500, None])      # 1% of 1 lakh / 2 per share = 500
        self.assertEqual(out[1]['risk_amount'], 1000.0)


if __name__ == '__main__':
    unittest.main()
