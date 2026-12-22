"""SSE stream snapshot (server.routers.stream._snapshot) branch coverage, DB mocked.

(The /api/stream route registration mirrors the trading router exactly — prefix='/api' + @router.get —
which serves in prod via `uvicorn server.main:app`; not asserted here because the local FastAPI build
represents prefixed-router routes differently, so even /api/positions looks "absent" locally.)
"""
import unittest
from unittest import mock

from server.routers import stream


class StreamSnapshotTest(unittest.TestCase):
    def test_missing_user_returns_error_and_closes_session(self):
        with mock.patch.object(stream, 'SessionLocal') as SL:
            db = SL.return_value
            db.get.return_value = None            # user not found
            r = stream._snapshot('trades', 999, {})
        self.assertIsInstance(r, dict)
        self.assertIn('error', r)
        db.close.assert_called_once()             # session always released (finally)

    def test_unknown_channel_returns_error_without_snapshot(self):
        with mock.patch.object(stream, 'SessionLocal') as SL, \
                mock.patch.object(stream, 'trades_snapshot') as ts:
            db = SL.return_value
            db.get.return_value = object()        # a valid (non-None) user
            r = stream._snapshot('bogus-channel', 999, {})
        self.assertIn('error', r)
        ts.assert_not_called()

    def test_trades_channel_delegates_to_trades_snapshot(self):
        with mock.patch.object(stream, 'SessionLocal') as SL, \
                mock.patch.object(stream, 'trades_snapshot', return_value={'pnl': {}}) as ts:
            db = SL.return_value
            db.get.return_value = object()
            r = stream._snapshot('trades', 5, {'mode': 'paper'})
        ts.assert_called_once()
        self.assertEqual(r, {'pnl': {}})

    def test_journal_channel_passes_int_paging(self):
        # Regression: the journal endpoint declares page/page_size as Query(...) objects; called directly
        # here (not via FastAPI) every such param MUST be passed as a real int, or the default stays a
        # Query object and paginate() throws -> the stream pushes {error} -> the FE crashes on .items.
        with mock.patch.object(stream, 'SessionLocal') as SL, \
                mock.patch('server.routers.insights.journal', return_value={'items': []}) as jn:
            db = SL.return_value
            db.get.return_value = object()
            r = stream._snapshot('journal', 7, {'page': '2'})
        kw = jn.call_args.kwargs
        self.assertIsInstance(kw['page'], int)
        self.assertIsInstance(kw['page_size'], int)
        self.assertEqual(r, {'items': []})

    def test_pipeline_channel_pushes_the_pipeline_health(self):
        # The Radar page's pipeline line is pushed over the stream (it was a once-a-minute browser poll).
        with mock.patch.object(stream, 'SessionLocal') as SL, \
                mock.patch('server.routers.pipeline.pipeline_health',
                           return_value={'status': 'ok', 'items': []}) as ph:
            db = SL.return_value
            user = object()
            db.get.return_value = user
            r = stream._snapshot('pipeline', 7, {})
        ph.assert_called_once_with(user=user, db=db)
        self.assertEqual(r, {'status': 'ok', 'items': []})
        db.close.assert_called_once()

    def test_pipeline_channel_is_read_less_often_than_the_radar(self):
        self.assertGreater(stream._CHANNEL_SECONDS['pipeline'], stream._POLL_SECONDS)
        self.assertLessEqual(stream._CHANNEL_SECONDS['pipeline'], 15)

    def test_pipeline_health_runs_when_called_directly_with_a_real_user(self):
        # Called outside FastAPI (as the stream does): must return the items, not trip on a Depends() default.
        import json
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from server import scanners
        from server.models import Base, Household, User
        from server.routers.pipeline import pipeline_health
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); db.add(h); db.flush()
        u = User(household_id=h.id, email='pipe@example.test', name='p'); db.add(u); db.commit()
        with mock.patch.object(scanners, 'radar_state', return_value={'data_mode': 'off'}):
            r = pipeline_health(user=u, db=db)
        self.assertIn(r['status'], ('ok', 'warn', 'bad'))
        self.assertEqual([i['key'] for i in r['items']], ['broker', 'feed', 'ranges', 'engine', 'decisions'])
        json.dumps(r, default=str)

    def test_notify_channel_lists_todays_orders_of_the_users_own_mode(self):
        from datetime import datetime, timedelta
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from server.models import Base, Household, Order, User
        from server.routers.trading import notify_snapshot
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); db.add(h); db.flush()
        u = User(household_id=h.id, email='n@example.test', name='N', trading_mode='live'); db.add(u); db.flush()
        other = User(household_id=h.id, email='o@example.test', name='O', trading_mode='live'); db.add(other); db.flush()
        mk = lambda **k: db.add(Order(**{'user_id': u.id, 'symbol': 'AAA', 'side': 'SHORT', 'qty': 7, 'entry': 100.0,
                                         'stop': 101.0, 'status': 'awaiting', 'mode': 'live', 'sim': 0,
                                         'created_at': datetime.utcnow(), **k}))
        mk(); mk(symbol='BBB', status='closed', pnl=-50.0, exit_reason='stop')
        mk(symbol='OLD', created_at=datetime.utcnow() - timedelta(days=2))      # not today
        mk(symbol='PAP', mode='paper')                                          # the other mode
        mk(symbol='SIM', sim=1)                                                 # a simulation row
        mk(symbol='OTH', user_id=other.id)                                      # somebody else's
        db.commit()
        self.assertEqual(notify_snapshot(db, u)['ctx'], 'live')
        u.sim_enabled = 1
        simmed = notify_snapshot(db, u)
        self.assertEqual((simmed['ctx'], [i['symbol'] for i in simmed['items']]), ('sim', ['SIM']))
        u.sim_enabled = 0
        got = notify_snapshot(db, u)['items']
        self.assertEqual(sorted(i['symbol'] for i in got), ['AAA', 'BBB'])
        b = next(i for i in got if i['symbol'] == 'BBB')
        self.assertEqual((b['status'], b['pnl'], b['exit_reason'], b['qty'], b['side']), ('closed', -50.0, 'stop', 7, 'SHORT'))
        self.assertEqual(set(got[0]), {'id', 'symbol', 'side', 'qty', 'status', 'entry', 'stop', 'fill_price', 'pnl', 'exit_reason', 'mode', 'source'})
        self.assertEqual(b['mode'], 'live')
        with mock.patch.object(stream, 'SessionLocal', return_value=db):
            self.assertEqual(len(stream._snapshot('notify', u.id, {})['items']), 2)
        self.assertEqual(stream._CHANNEL_SECONDS['notify'], 5)


if __name__ == '__main__':
    unittest.main()


class StreamHoldsNoDatabaseConnectionTest(unittest.TestCase):
    """2026-12-22: each open page's stream kept a database connection for as long as the page was open."""
    def test_the_sign_in_check_gives_its_connection_back(self):
        from unittest.mock import MagicMock, patch
        from fastapi import HTTPException
        db = MagicMock()
        with patch.object(stream, 'SessionLocal', return_value=db), patch('server.auth.current_user', return_value=MagicMock(id=7)):
            self.assertEqual(stream._signed_in_user_id(MagicMock()), 7)
        db.close.assert_called_once()
        db = MagicMock()
        with patch.object(stream, 'SessionLocal', return_value=db), patch('server.auth.current_user', return_value=None):
            with self.assertRaises(HTTPException) as e:
                stream._signed_in_user_id(MagicMock())
        self.assertEqual(e.exception.status_code, 401)
        db.close.assert_called_once()
