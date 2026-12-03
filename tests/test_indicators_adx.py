"""ADX (Wilder) — trend strength: high in a trend, ~0 in chop, directional via +DI/-DI."""
import unittest
from radar.indicators import adx


class AdxTest(unittest.TestCase):
    def test_strong_uptrend_high_adx_and_bullish_di(self):
        n = 80
        h = [100 + i for i in range(n)]
        l = [99 + i for i in range(n)]
        c = [99.5 + i for i in range(n)]
        r = adx(h, l, c, 14)
        self.assertIsNotNone(r)
        self.assertGreater(r['adx'], 50)
        self.assertGreater(r['plus_di'], r['minus_di'])   # up-trend direction

    def test_chop_low_adx(self):
        n = 80
        h = [100 + (i % 2) for i in range(n)]
        l = [99 + (i % 2) for i in range(n)]
        c = [99.5 + (i % 2) for i in range(n)]
        r = adx(h, l, c, 14)
        self.assertIsNotNone(r)
        self.assertLess(r['adx'], 15)

    def test_too_short_returns_none(self):
        self.assertIsNone(adx([1, 2, 3], [1, 2, 3], [1, 2, 3], 14))

    def test_mismatched_lengths_returns_none(self):
        self.assertIsNone(adx([1, 2, 3, 4], [1, 2, 3], [1, 2, 3], 1))


if __name__ == '__main__':
    unittest.main()
