"""`_s` must round + cap numeric journal fields so they never overflow the String(16) columns.

Regression: an unrounded float (274.9100000000001 -> 18 chars) overflowed SIGNAL_LOGS.ENTRY/STOP
(ORA-12899) and failed every journal sweep — signal history stopped persisting and the failing
statement spammed the logs.
"""
import unittest
from server.journaling import _s


class JournalNumFormatTest(unittest.TestCase):
    def test_rounds_off_float_dust(self):
        self.assertEqual(_s(274.9100000000001), '274.91')
        self.assertEqual(_s(7523.730000000001), '7523.73')
        self.assertEqual(_s(2.3599999999), '2.36')

    def test_never_exceeds_column_width(self):
        for v in (274.9100000000001, 7523.730000000001, 150234.735, 196000.0, 1e9 / 7, -333.3333333):
            self.assertLessEqual(len(_s(v)), 16, f'{v!r} overflows String(16)')

    def test_none_and_nonnumeric_passthrough(self):
        self.assertIsNone(_s(None))
        self.assertEqual(_s('x'), 'x')
        self.assertLessEqual(len(_s('a' * 50)), 16)   # capped even for a stray long string


if __name__ == '__main__':
    unittest.main()
