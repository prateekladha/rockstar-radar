"""The model's card on the Trades rows: the right stock, every row kind, display only, and never a reason for a page to fail."""
import json
import unittest
from unittest.mock import patch
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from server import lessons, model_view
from server.models import Base, ModelView, Order, User

DOC = {'as_of': '2026-12-22', 'since': '2026-11-26', 'test': {'days': 1, 'of': 60, 'confident_days': 0, 'avg': 0.0},
       'base': {'faded': 54, 'rose': 51},
       'stocks': {'SBIN': {'orb': {'n': 4, 'won': 1, 'net': -1230}, 'gap_up': {'n': 212, 'faded': 123},
                           'pick': {'day': '2026-12-22', 'side': 'SHORT', 'net_pct': 0.3}}}}


def session(doc=DOC):
    eng = create_engine('sqlite://'); Base.metadata.create_all(eng); db = sessionmaker(bind=eng, future=True)()
    if doc is not None:
        db.add(ModelView(name='latest', data=doc if isinstance(doc, str) else json.dumps(doc))); db.commit()
    model_view.clear_cache()
    return db


class ModelViewTest(unittest.TestCase):
    def tearDown(self):
        model_view.clear_cache()

    def test_the_card_of_the_rows_stock_with_the_shared_facts(self):
        db = session()
        c = model_view.card(db, 'NSE:SBIN-EQ')
        self.assertEqual(c['orb'], {'n': 4, 'won': 1, 'net': -1230})
        self.assertEqual((c['as_of'], c['since'], c['test']['of'], c['base']['faded']), ('2026-12-22', '2026-11-26', 60, 54))
        self.assertIsNone(model_view.card(db, 'NSE:TCS-EQ'))          # a stock the model does not know: no card, no guess

    def test_no_document_or_a_broken_one_shows_nothing(self):
        for doc in (None, 'not json', {'as_of': 'x'}, {'stocks': []}):
            db = session(doc)
            self.assertIsNone(model_view.card(db, 'SBIN'), doc)
            self.assertEqual(model_view.attach(db, [{'symbol': 'NSE:SBIN-EQ'}]), [{'symbol': 'NSE:SBIN-EQ'}])

    def test_a_failing_read_keeps_the_rows(self):
        db = session()
        db.get = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('db down'))
        rows = [{'symbol': 'NSE:SBIN-EQ', 'qty': 5}]
        self.assertEqual(model_view.attach(db, rows), rows)

    def test_every_row_kind_carries_it_and_nothing_else_changes(self):
        db = session()
        u = User(email='u@x', name='U', trading_mode='paper', household_id=1); db.add(u); db.commit()
        rows = [{'symbol': 'NSE:SBIN-EQ', 'side': 'SHORT', 'qty': 10, 'kind': 'exit'}, {'symbol': 'NSE:TCS-EQ', 'kind': 'exit'}]
        for kind in ('awaiting', 'working', 'open'):
            out = lessons.on_rows(db, u, [dict(r) for r in rows], kind, 'paper')
            self.assertEqual(out[0]['model']['orb']['n'], 4, kind)
            self.assertNotIn('model', out[1])
            self.assertEqual({k: v for k, v in out[0].items() if k != 'model'}, rows[0])
        at = datetime(2026, 12, 22, 4, 0)
        o = Order(user_id=u.id, symbol='NSE:SBIN-EQ', side='SHORT', qty=10, entry=100.0, fill_price=100.0, stop=101.0, exit_price=99.0,
                  status='closed', mode='paper', sim=0, source='auto', filled_at=at, created_at=at, pnl=10.0)
        db.add(o); db.commit()
        out = lessons.on_history(db, u, [o], [o.public()], 'paper')
        self.assertEqual(out[0]['model']['pick']['side'], 'SHORT')

    def test_the_document_is_read_once_per_few_minutes(self):
        db = session()
        model_view.card(db, 'SBIN')
        row = db.get(ModelView, 'latest'); row.data = json.dumps({**DOC, 'stocks': {}}); db.commit()
        self.assertIsNotNone(model_view.card(db, 'SBIN'))               # cached
        model_view.clear_cache()
        self.assertIsNone(model_view.card(db, 'SBIN'))

    def test_the_morning_pick_shows_only_on_its_own_day(self):
        db = session()
        db.add(ModelView(name='today', data=json.dumps({'day': '2026-12-23', 'at': '09:20:05', 'sure': False,
                                                         'picks': [{'stock': 'SBIN', 'side': 'SHORT', 'rank': 1},
                                                                   {'stock': 'NEWCO', 'side': 'SHORT', 'rank': 2},
                                                                   {'stock': 'BUYCO', 'side': 'LONG', 'rank': 1, 'side_test': True}]}))); db.commit()
        with patch.object(model_view, '_today_ist', return_value='2026-12-23'):
            model_view.clear_cache()
            self.assertEqual(model_view.card(db, 'NSE:SBIN-EQ')['today'], {'stock': 'SBIN', 'side': 'SHORT', 'rank': 1, 'sure': False, 'at': '09:20:05'})
            self.assertEqual(model_view.card(db, 'NSE:NEWCO-EQ')['today']['rank'], 2)    # picked, though it has no evening card
            self.assertNotIn('today', model_view.card(db, 'NSE:TCS-EQ') or {})
            self.assertEqual(model_view.card(db, 'NSE:BUYCO-EQ')['today']['side'], 'LONG')   # the BUY side test passes through as it is
            self.assertTrue(model_view.card(db, 'NSE:BUYCO-EQ')['today']['side_test'])
        with patch.object(model_view, '_today_ist', return_value='2026-12-24'):          # yesterday's picks are not today's
            model_view.clear_cache()
            self.assertNotIn('today', model_view.card(db, 'NSE:SBIN-EQ'))
            self.assertIsNone(model_view.card(db, 'NSE:NEWCO-EQ'))


if __name__ == '__main__':
    unittest.main()


class ModelPicksTest(unittest.TestCase):
    """The Trades page's own picks box: today's picks only on their own day, the last finished day with its results."""
    def tearDown(self):
        model_view.clear_cache()

    def test_today_and_last_day(self):
        doc = json.loads(json.dumps(DOC))
        doc['stocks']['HAL'] = {'pick': {'day': '2026-12-22', 'side': 'SHORT', 'net_pct': -0.2}}
        doc['stocks']['VAML'] = {'pick': {'day': '2026-12-19', 'side': 'SHORT', 'net_pct': 0.5}}   # an older day: not in "last"
        db = session(doc)
        today = {'day': '2026-12-23', 'at': '09:20:05', 'sure': False,
                 'picks': [{'stock': 'BSE', 'side': 'SHORT', 'rank': 1}, {'stock': 'SBIN', 'side': 'LONG', 'rank': 1, 'side_test': True}]}
        db.add(ModelView(name='today', data=json.dumps(today))); db.commit()
        with patch.object(model_view, '_today_ist', return_value='2026-12-23'):
            p = model_view.picks(db)
        self.assertEqual([(x['stock'], x['side'], x['side_test']) for x in p['today']['picks']],
                         [('BSE', 'SHORT', False), ('SBIN', 'LONG', True)])
        self.assertFalse(p['today']['sure'])
        self.assertEqual(p['last']['day'], '2026-12-22')
        self.assertEqual([(x['stock'], x['net_pct']) for x in p['last']['picks']], [('HAL', -0.2), ('SBIN', 0.3)])
        self.assertEqual(p['test']['of'], 60)
        with patch.object(model_view, '_today_ist', return_value='2026-12-24'):
            self.assertNotIn('today', model_view.picks(db))          # yesterday's morning picks are never shown as today's

    def test_nothing_or_a_failing_read_shows_nothing(self):
        self.assertEqual(model_view.picks(session(None)), {})
        db = session()
        db.get = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('db down'))
        self.assertEqual(model_view.picks(db), {})

    def test_the_daily_jobs_status_is_shown_ok_or_failed(self):
        db = session()
        self.assertNotIn('jobs', model_view.picks(db))                                   # no job has run yet: nothing
        db.add(ModelView(name='job_morning', data=json.dumps({'job': 'morning', 'day': '2026-12-29', 'ok': False,
                                                                'error': 'pull model-panel: could not read', 'ended': '09:13'})))
        db.add(ModelView(name='job_evening', data=json.dumps({'job': 'evening', 'day': '2026-12-28', 'ok': True, 'ended': '17:02',
                                                                'lines': ['TEST SO FAR: 4 days']})))
        db.commit()
        j = model_view.picks(db)['jobs']
        self.assertEqual(j['morning'], {'day': '2026-12-29', 'ok': False, 'ended': '09:13', 'error': 'pull model-panel: could not read'})
        self.assertEqual(j['evening'], {'day': '2026-12-28', 'ok': True, 'ended': '17:02', 'error': None})

    def test_a_run_that_never_wrote_its_row_shows_as_missed(self):
        from datetime import timedelta, timezone
        IST = timezone(timedelta(hours=5, minutes=30))
        db = session()
        db.add(ModelView(name='job_evening', data=json.dumps({'job': 'evening', 'day': '2026-12-28', 'ok': True, 'ended': '17:02'})))
        db.commit()
        def at(y, mo, d, h, mi):
            with patch.object(model_view, '_now_ist', return_value=datetime(y, mo, d, h, mi, tzinfo=IST)):
                return model_view.picks(db)['jobs'].get('missed')
        self.assertIsNone(at(2026, 12, 29, 9, 25))                 # Tue: the pick is not due yet
        self.assertEqual(at(2026, 12, 29, 9, 31), ['morning'])     # 9:20 came and went with no row for today
        self.assertEqual(at(2026, 12, 28, 20, 0), ['morning'])     # Mon: the evening ran; no morning row for the 28th
        self.assertEqual(at(2026, 12, 29, 19, 50), ['morning', 'evening'])
        self.assertIsNone(at(2027, 1, 26, 12, 0))                  # Republic Day: no market, nothing is missed
        self.assertIsNone(at(2027, 1, 2, 12, 0))                   # a Saturday

    def test_nothing_is_called_missed_before_the_jobs_exist(self):
        db = session()
        with patch.object(model_view, '_now_ist', return_value=datetime(2026, 12, 29, 12, 0)):
            self.assertNotIn('jobs', model_view.picks(db))

    def test_a_broken_job_row_never_breaks_the_box(self):
        db = session()
        db.add(ModelView(name='job_morning', data='not json')); db.commit()
        p = model_view.picks(db)
        self.assertNotIn('jobs', p)
        self.assertEqual(p['last']['day'], '2026-12-22')

    def test_the_route_needs_a_login_and_returns_the_box(self):
        from server.routers import trading
        db = session()
        self.assertEqual(trading.model_picks(user=None, db=db)['last']['day'], '2026-12-22')
        self.assertTrue(any(r.path == '/api/model/picks' for r in trading.router.routes))
