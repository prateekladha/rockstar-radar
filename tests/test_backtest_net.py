"""The net-of-cost backtest view: costs are deducted, sizing follows the account, capital is a hard limit."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'tools'))
import backtest_net as bn  # noqa: E402


def trade(sym, t0, t1, entry=100.0, exit_=102.0, qty=6000, side='LONG'):
    d = 1 if side == 'LONG' else -1
    pnl = (exit_ - entry) * qty * d
    return {'symbol': sym, 'side': side, 'day': t0[:10], 't_entry': t0, 'at': t1, 'entry': entry, 'qty': qty,
            'pnl': pnl, 'result_r': pnl / 6000.0}


class NetBacktestTest(unittest.TestCase):
    CFG = {'max_position_notional_mult': 0}

    def test_costs_and_slippage_reduce_the_result(self):
        t = [trade('A', '2026-12-01T09:30:00', '2026-12-01T10:30:00')]
        free = bn.apply_reality(t, self.CFG, capital=600000, slippage_bps=0)[0]
        slipped = bn.apply_reality(t, self.CFG, capital=600000, slippage_bps=5)[0]
        self.assertEqual(free['qty'], 6000)                       # 1% of 6L = the harness's own 6,000 risk
        self.assertLess(free['net'], free['gross'])               # charges alone
        self.assertAlmostEqual(free['net'] - slipped['net'], (100 + 102) * 6000 * 5 / 1e4, places=2)

    def test_position_is_sized_from_the_account(self):
        t = [trade('A', '2026-12-01T09:30:00', '2026-12-01T10:30:00')]
        self.assertEqual(bn.apply_reality(t, self.CFG, capital=200000)[0]['qty'], 2000)

    def test_capital_and_position_limits_skip_trades(self):
        t = [trade(s, '2026-12-01T09:30:00', '2026-12-01T15:00:00') for s in 'ABC']
        # each trade: 1,000 shares x 100 = 1L notional = 20k margin at 5x; a 1L account carries 5 such, so
        # all three fit by capital, but a 2-position limit stops the third
        self.assertEqual(len(bn.apply_reality(t, self.CFG, capital=100000)), 3)
        self.assertEqual(len(bn.apply_reality(t, self.CFG, capital=100000, max_positions=2)), 2)
        # with 1x leverage the second trade has no free margin left
        self.assertEqual(len(bn.apply_reality(t, self.CFG, capital=100000, leverage=1.0)), 1)

    def test_entry_cutoff(self):
        t = [trade('A', '2026-12-01T09:30:00', '2026-12-01T10:00:00'), trade('B', '2026-12-01T11:00:00', '2026-12-01T12:00:00')]
        self.assertEqual([r['symbol'] for r in bn.apply_reality(t, self.CFG, capital=600000, entry_until='10:15')], ['A'])


if __name__ == '__main__':
    unittest.main()
