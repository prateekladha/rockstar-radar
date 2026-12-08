"""#1: SEMI signals ping the user on Telegram (their own alert bot) with a link to confirm."""
import unittest
from unittest.mock import Mock, patch

from server import notifications as nt


class AwaitingNotifyTest(unittest.TestCase):
    def _db(self, cfg):
        db = Mock(); db.query.return_value.filter_by.return_value.first.return_value = cfg
        return db

    def test_dm_dispatched_when_bot_configured(self):
        # The DB read is synchronous; the network send is dispatched (daemon thread) so it never stalls
        # the engine tick — assert on the dispatch, not a blocking send.
        cfg = Mock(channels={'telegram': True}, telegram_token_enc=b'x', telegram_chat_id='123')
        with patch('server.crypto.decrypt', return_value='TOK'), \
             patch('server.notifications._dispatch_telegram') as disp:
            ok = nt.notify_awaiting_confirm(self._db(cfg), Mock(email='u@x'), symbol='X', side='LONG',
                                            qty=10, entry=100, stop=98, target=106, strategy='ORB')
        self.assertTrue(ok)
        self.assertIn('Confirm needed', disp.call_args[0][0])
        self.assertIn('/trades', disp.call_args[0][0])
        self.assertEqual(disp.call_args[0][1:], ('TOK', '123'))

    def test_noop_without_bot(self):
        with patch('server.notifications._dispatch_telegram') as disp:
            ok = nt.notify_awaiting_confirm(self._db(None), Mock(email='u@x'), symbol='X', side='LONG',
                                            qty=10, entry=100, stop=98, target=106, strategy='ORB')
        self.assertFalse(ok)
        disp.assert_not_called()

    def test_respects_telegram_channel_off(self):
        cfg = Mock(channels={'telegram': False}, telegram_token_enc=b'x', telegram_chat_id='123')
        with patch('server.notifications._dispatch_telegram') as disp:
            self.assertFalse(nt.notify_awaiting_confirm(self._db(cfg), Mock(email='u@x'), symbol='X',
                             side='LONG', qty=10, entry=100, stop=98, target=106, strategy='ORB'))
            disp.assert_not_called()


if __name__ == '__main__':
    unittest.main()
