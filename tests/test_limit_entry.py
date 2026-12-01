"""Entries are LIMIT orders (option B): fill only when the market reaches the level from the correct
side, AT the level — never chase a price that's already blown past it, never fill at a stale level.

Regression for SUNPHARMA (2026-12-01): a SHORT with entry 1924.2 filled at 1924.2 while the market was
already at 1919 — impossible for a real sell order. It must rest instead."""
import unittest

from server.models import Order
from server.order_engine import _entry_triggered, process_paper

SLIP = {'paper_slippage_bps': 20}   # configured slippage must NOT touch a resting-limit fill


def _pending(side, entry, stop):
    return Order(side=side, entry=entry, stop=stop, status='pending', qty=100, mode='paper', source='signal')


class ShortLimitEntryTest(unittest.TestCase):
    def test_does_not_fill_when_market_already_below_level(self):
        # THE BUG: SHORT 1924.2, market 1919 (already below) → you cannot sell at 1924.2 → must NOT fill.
        o = _pending('SHORT', 1924.2, 1930.0)
        self.assertFalse(_entry_triggered(o, 1919.0))
        self.assertFalse(process_paper(o, 1919.0, SLIP))
        self.assertEqual(o.status, 'pending')          # rests, waits for price to return to the level
        self.assertIsNone(o.fill_price)

    def test_fills_at_level_when_market_reaches_it(self):
        o = _pending('SHORT', 1924.2, 1930.0)
        self.assertTrue(process_paper(o, 1924.2, SLIP))
        self.assertEqual(o.status, 'open')
        self.assertEqual(o.fill_price, 1924.2)          # AT the limit, no adverse slippage

    def test_fills_at_level_when_market_above(self):
        o = _pending('SHORT', 1924.2, 1930.0)
        self.assertTrue(process_paper(o, 1930.0, SLIP))
        self.assertEqual(o.fill_price, 1924.2)          # sell-limit: your price or better, modelled at level


class LongLimitEntryTest(unittest.TestCase):
    def test_does_not_fill_when_market_already_above_level(self):
        o = _pending('LONG', 500.0, 490.0)
        self.assertFalse(_entry_triggered(o, 505.0))
        self.assertFalse(process_paper(o, 505.0, SLIP))
        self.assertEqual(o.status, 'pending')

    def test_fills_at_level_when_market_at_or_below(self):
        o = _pending('LONG', 500.0, 490.0)
        self.assertTrue(process_paper(o, 499.0, SLIP))
        self.assertEqual(o.status, 'open')
        self.assertEqual(o.fill_price, 500.0)


if __name__ == '__main__':
    unittest.main()
