"""Paper effective capital = configured capital + today's realised auto P&L (gated by
paper_capital_includes_realized, default ON). Floored at 0. Not used for the kill-switch baseline."""
import unittest
from unittest.mock import patch

from server import order_engine as oe


class EffectiveCapitalTest(unittest.TestCase):
    def _eff(self, base, realized, sdata=None, cfg=None):
        with patch.object(oe, '_realized_today', return_value=realized):
            return oe._effective_capital(None, None, base, sdata or {}, cfg or {})

    def test_adds_realized_gain(self):
        self.assertEqual(self._eff(196000, 5000), 201000)     # up day → size up

    def test_subtracts_realized_loss(self):
        self.assertEqual(self._eff(196000, -6675), 189325)    # today's actual: down → size down

    def test_floored_at_zero(self):
        self.assertEqual(self._eff(100000, -250000), 0.0)     # never negative capital

    def test_flag_off_returns_base(self):
        self.assertEqual(self._eff(196000, -6675, cfg={'paper_capital_includes_realized': False}), 196000)

    def test_per_user_override_wins(self):
        # user setting beats config default
        self.assertEqual(self._eff(196000, -6675,
                         sdata={'paper_capital_includes_realized': False},
                         cfg={'paper_capital_includes_realized': True}), 196000)


if __name__ == '__main__':
    unittest.main()
