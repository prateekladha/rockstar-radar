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
