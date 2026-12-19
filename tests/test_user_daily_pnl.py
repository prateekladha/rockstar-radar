"""Each user gets their OWN end-of-session P&L on their OWN Telegram bot (AlertConfig), independent
of the shared support bot. Sent only when they have a bot configured AND had activity today."""
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import now_ist
from server import notifications
from server.db import Base
from server.models import AlertConfig, Order, User


class UserDailyPnlTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, future=True)()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _user(self, uid, *, bot=True):
        self.db.add(User(id=uid, household_id=1, email=f'u{uid}@x.com', name=f'U{uid}'))
        if bot:
            self.db.add(AlertConfig(user_id=uid, telegram_token_enc=b'enc', telegram_chat_id=f'chat{uid}'))
        self.db.commit()

    def _closed(self, uid, pnl):
        # mark_closed writes closed_at as naive UTC; use tz-aware UTC 'now' so it maps to today IST.
        self.db.add(Order(user_id=uid, status='closed', closed_at=datetime.now(timezone.utc), pnl=pnl))
        self.db.commit()

    def _run(self):
        with mock.patch('server.crypto.decrypt', return_value='PERUSERTOKEN'), \
             mock.patch.object(notifications, 'send_telegram', return_value={'ok': True}) as send:
            sent = notifications.notify_user_daily_pnl(self.db)
        return sent, send

    def test_sends_to_users_own_bot_with_their_pnl(self):
        self._user(1)
        self._closed(1, 2370.0)
        self._closed(1, -500.0)
        sent, send = self._run()
        self.assertEqual(sent, 1)
        _, kwargs = send.call_args
        self.assertEqual(kwargs['token'], 'PERUSERTOKEN')   # user's own bot, not support
        self.assertEqual(kwargs['chat_id'], 'chat1')
        self.assertIn('1,870', send.call_args[0][0])        # 2370 - 500 realised, rendered

    def test_a_live_user_gets_fyers_figure_not_the_sum_of_platform_rows(self):
        # Owner 2026-12-18: Telegram said the platform rows' sum (2,435); FYERS's figure for the day was 1,276.
        self.db.add(User(id=1, household_id=1, email='u1@x.com', name='U1', trading_mode='live'))
        self.db.add(AlertConfig(user_id=1, telegram_token_enc=b'enc', telegram_chat_id='chat1'))
        self.db.commit()
        now = datetime.now(timezone.utc)
        self.db.add(Order(user_id=1, status='closed', closed_at=now, pnl=2435.25, mode='live'))
        self.db.add(Order(user_id=1, status='closed', closed_at=now, pnl=9999.0, mode='paper'))     # never mixed in
        self.db.add(Order(user_id=1, status='closed', closed_at=now, pnl=7777.0, mode='live', sim=1))
        self.db.commit()
        fy = {'gross': 1275.72, 'realized': 1275.72, 'unrealized': 0.0, 'stocks': 8, 'open': 0}
        with mock.patch.object(notifications, '_fyers_today', return_value=fy):
            sent, send = self._run()
        text = send.call_args[0][0]
        self.assertEqual(sent, 1)
        self.assertIn('FYERS account: <b>₹1,276</b> before charges · 8 stocks', text)
        self.assertIn('of which platform trades: ₹2,435 · 1 closed', text)
        self.assertNotIn('9,999', text); self.assertNotIn('7,777', text)
        with mock.patch.object(notifications, '_fyers_today', return_value=None):                  # FYERS not readable
            sent, send = self._run()
        self.assertIn('Platform trades only (FYERS figure not available): <b>₹2,435</b>', send.call_args[0][0])

    def test_fyers_today_reads_positions_for_live_users_only(self):
        live = types.SimpleNamespace(id=1, trading_mode='live', sim_enabled=0)
        own = types.SimpleNamespace(app_id='A', token_enc=b'x')
        snap = {'eq_realized': 1275.72, 'eq_unrealized': 0.0,
                'eq_per_symbol': {'SBIN': {'net_qty': 0}, 'TMPV': {'net_qty': 0}}}
        with mock.patch('server.scanners._own_broker', return_value=own), \
             mock.patch('server.scanners._token_is_fresh_today', return_value=True), \
             mock.patch('server.crypto.decrypt', return_value='T'), \
             mock.patch('server.broker_orders.broker_pnl_snapshot', return_value=snap) as rd:
            got = notifications._fyers_today(self.db, live)
            self.assertEqual((got['gross'], got['stocks'], got['open']), (1275.72, 2, 0))
            self.assertIsNone(notifications._fyers_today(self.db, types.SimpleNamespace(id=2, trading_mode='paper', sim_enabled=0)))
            self.assertIsNone(notifications._fyers_today(self.db, types.SimpleNamespace(id=3, trading_mode='live', sim_enabled=1)))
            self.assertEqual(rd.call_count, 1)
        with mock.patch('server.scanners._own_broker', return_value=own), \
             mock.patch('server.scanners._token_is_fresh_today', return_value=True), \
             mock.patch('server.crypto.decrypt', return_value='T'), \
             mock.patch('server.broker_orders.broker_pnl_snapshot', side_effect=RuntimeError('down')), \
             mock.patch('server.fyers_pnl.today_row', return_value={'gross': 900.0}):
            self.assertEqual(notifications._fyers_today(self.db, live)['gross'], 900.0)             # the stored day row

    def test_flat_day_no_activity_is_skipped(self):
        self._user(1)   # bot configured but no trades today, nothing open
        sent, send = self._run()
        self.assertEqual(sent, 0)
        send.assert_not_called()

    def test_user_without_bot_is_skipped(self):
        self._user(1, bot=False)
        self._closed(1, 100.0)
        sent, send = self._run()
        self.assertEqual(sent, 0)
        send.assert_not_called()

    def test_each_user_gets_their_own(self):
        self._user(1); self._user(2)
        self._closed(1, 100.0)
        self._closed(2, -50.0)
        sent, send = self._run()
        self.assertEqual(sent, 2)
        chats = {c.kwargs['chat_id'] for c in send.call_args_list}
        self.assertEqual(chats, {'chat1', 'chat2'})


if __name__ == '__main__':
    unittest.main()
