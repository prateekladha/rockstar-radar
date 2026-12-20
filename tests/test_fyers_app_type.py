"""FYERS app types at onboarding (owner 2026-12-20): only a TRADING app (App ID -200) may place orders, and only from the
static IP registered in it. A new user was told neither; a data-only app could even be switched to Live."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server import broker_orders as bo
from server.models import Base, BrokerConnection, Household, User
from server.routers import brokers, family


class Req:
    base_url = 'https://x.test/'
    def __init__(self, body=None): self._b = body
    async def json(self): return self._b


class FyersAppTypeTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        self.h = Household(name='h'); self.db.add(self.h); self.db.flush()
        self.admin = User(household_id=self.h.id, email='a@example.test', name='A', role='admin', trading_mode='paper')
        self.m = User(household_id=self.h.id, email='m@example.test', name='M', role='trader', trading_mode='paper')
        self.db.add_all([self.admin, self.m]); self.db.commit()

    def connect(self, user, app_id):
        self.db.add(BrokerConnection(user_id=user.id, broker='fyers', app_id=app_id, capability='all')); self.db.commit()

    def set_mode(self, user, mode):
        return asyncio.run(family.set_member(user.id, Req({'trading_mode': mode}), user=self.admin, db=self.db))

    def test_kind_from_the_app_id(self):
        for app_id, kind in (('ABCD1234-200', 'trading'), (' ABCD1234-200 ', 'trading'), ('ABCD1234-100', 'data'),
                             ('ABCD1234-102', 'data'), ('ABCD1234', None), ('', None), (None, None)):
            self.assertEqual(bo.app_kind(app_id), kind, app_id)

    def test_a_data_app_never_reaches_fyers_with_an_order(self):
        with patch.object(bo, '_model') as model, patch.object(bo, '_call') as call:
            with self.assertRaises(bo.OrderError) as e:
                bo.place_live_order('ABCD1234-100', 'T', symbol='NSE:SBIN-EQ', side='LONG', qty=1, entry=1.0, stop=0.9, target=None)
            self.assertIn('-200', str(e.exception))
            with self.assertRaises(bo.OrderError):
                bo.place_delivery_order('ABCD1234-100', 'T', symbol='NSE:SBIN-EQ', side='BUY', qty=1)
            model.assert_not_called(); call.assert_not_called()

    def test_a_trading_app_places_as_before(self):
        with patch.object(bo, '_model'), patch.object(bo, '_call', return_value={'s': 'ok', 'id': 'B1'}):
            self.assertEqual(bo.place_live_order('ABCD1234-200', 'T', symbol='NSE:SBIN-EQ', side='LONG', qty=1,
                                                 entry=1.0, stop=0.9, target=None, bracket=False), 'B1')

    def test_live_needs_a_trading_app(self):
        r = self.set_mode(self.m, 'live')                           # nothing connected
        self.assertEqual((r.status_code, self.m.trading_mode), (409, 'paper'))
        self.connect(self.m, 'ABCD1234-100')
        r = self.set_mode(self.m, 'live')
        self.assertEqual((r.status_code, self.m.trading_mode), (409, 'paper'))
        self.assertIn(b'data-only', r.body)
        self.db.query(BrokerConnection).update({'app_id': 'ABCD1234-200'}); self.db.commit()
        self.assertTrue(self.set_mode(self.m, 'live')['ok'])
        self.assertEqual(self.m.trading_mode, 'live')

    def test_back_to_paper_and_other_changes_are_never_blocked(self):
        self.m.trading_mode = 'live'; self.db.commit()              # live already, no app: other edits still work
        self.assertTrue(asyncio.run(family.set_member(self.m.id, Req({'role': 'trader', 'trading_mode': 'live'}),
                                                      user=self.admin, db=self.db))['ok'])
        self.assertTrue(self.set_mode(self.m, 'paper')['ok'])

    def test_broker_page_data(self):
        self.connect(self.m, 'ABCD1234-100')
        with patch.dict(os.environ, {'BROKER_EGRESS_IP': ' 203.0.113.7 '}):
            d = brokers.get_broker(Req(), user=self.m, db=self.db)
        self.assertEqual((d['server_ip'], d['trading_mode'], d['active']['app_kind']), ('203.0.113.7', 'paper', 'data'))
        with patch.dict(os.environ, {'BROKER_EGRESS_IP': ''}):
            self.assertIsNone(brokers.get_broker(Req(), user=self.m, db=self.db)['server_ip'])


if __name__ == '__main__':
    unittest.main()
