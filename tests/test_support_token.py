"""The owner/support Telegram token (SUPPORT_TELEGRAM_BOT_TOKEN) may be stored ENCRYPTED (Fernet, like
per-user alert tokens, so the raw token isn't in plaintext in the vault) or plaintext. _support_token
decrypts when it can and falls back to the raw value otherwise."""
import unittest
from unittest import mock

from server import notifications


class SupportTokenTest(unittest.TestCase):
    def test_encrypted_value_is_decrypted(self):
        with mock.patch.dict('os.environ', {'SUPPORT_TELEGRAM_BOT_TOKEN': 'gAAAAACIPHERTEXT'}), \
             mock.patch('server.crypto.decrypt', return_value='123:REALTOKEN') as dec:
            self.assertEqual(notifications._support_token(), '123:REALTOKEN')
        dec.assert_called_once_with('gAAAAACIPHERTEXT')

    def test_plaintext_value_passes_through(self):
        # decrypt() returns None for a non-ciphertext value -> use it as-is.
        with mock.patch.dict('os.environ', {'SUPPORT_TELEGRAM_BOT_TOKEN': '123:PLAINTOKEN'}), \
             mock.patch('server.crypto.decrypt', return_value=None):
            self.assertEqual(notifications._support_token(), '123:PLAINTOKEN')

    def test_unset_is_empty(self):
        with mock.patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('SUPPORT_TELEGRAM_BOT_TOKEN', None)
            self.assertEqual(notifications._support_token(), '')


if __name__ == '__main__':
    unittest.main()
