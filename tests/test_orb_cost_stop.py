"""ORB cost stop (owner decision 2026-12-29, key orb_cost_stop_at_r): once an ORB auto trade is +0.5R, its stop moves
to entry + round-trip charges + a slippage allowance, so it can no longer end as a loss. Paper and live."""
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from server import broker_orders as bo
from server import order_engine as oe
from server.charges import round_trip_charges
from tests.test_one_book import OneBookTest

CFG = {'orb_cost_stop_at_r': 0.5, 'orb_cost_stop_slip_bps': 3}


def row(**kw):
    d = dict(source='auto', side='LONG', fill_price=1000.0, init_stop=950.0, stop=950.0, qty=100, be_moved=0,
             symbol='NSE:X-EQ')
    d.update(kw)
    return SimpleNamespace(**d)


def cost_level(fill, qty, side):
    per = round_trip_charges(fill * qty, fill * qty)['total'] / qty + 2 * 3e-4 * fill
    return fill + per if side == 'LONG' else fill - per


class CostStopRuleTest(unittest.TestCase):
    def setUp(self):
        p = patch.object(bo, 'tick_size', return_value=0.05); p.start(); self.addCleanup(p.stop)

    def test_not_before_half_r(self):
        self.assertIsNone(oe._orb_cost_stop(row(), 1024.9, CFG))

    def test_long_moves_to_entry_plus_charges_at_half_r(self):
        new = oe._orb_cost_stop(row(), 1025.0, CFG)
        want = cost_level(1000.0, 100, 'LONG')
        self.assertIsNotNone(new)
        self.assertGreaterEqual(new, want)                    # covers charges and slippage
        self.assertLess(new - want, 0.05 + 1e-9)              # rounded up by at most one tick
        self.assertAlmostEqual(round(new / 0.05) * 0.05, new, places=6)

    def test_short_mirror(self):
        new = oe._orb_cost_stop(row(side='SHORT', init_stop=1050.0, stop=1050.0), 975.0, CFG)
        want = cost_level(1000.0, 100, 'SHORT')
        self.assertLessEqual(new, want)
        self.assertLess(want - new, 0.05 + 1e-9)

    def test_only_orb_auto_rows(self):
        for src in ('auto_smc', 'manual', 'fyers'):
            self.assertIsNone(oe._orb_cost_stop(row(source=src), 1040.0, CFG), src)

    def test_once_only_and_off_switch(self):
        self.assertIsNone(oe._orb_cost_stop(row(be_moved=1), 1040.0, CFG))
        self.assertIsNone(oe._orb_cost_stop(row(), 1040.0, {'orb_cost_stop_at_r': 0}))
        self.assertIsNone(oe._orb_cost_stop(row(), 1040.0, {}))

    def test_a_stop_already_moved_is_not_touched(self):
        self.assertIsNone(oe._orb_cost_stop(row(stop=1010.0), 1040.0, CFG))       # already tighter (user's move)
        self.assertIsNone(oe._orb_cost_stop(row(side='SHORT', init_stop=1050.0, stop=990.0), 960.0, CFG))

    def test_a_stop_the_user_moved_is_theirs(self):
        self.assertIsNone(oe._orb_cost_stop(row(stop=940.0), 1040.0, CFG))        # widened by the user: left alone

    def test_not_through_the_price(self):
        # A tiny R: +0.5R is reached while the price is still below the cost level - the stop would fire at once.
        self.assertIsNone(oe._orb_cost_stop(row(init_stop=999.0, stop=999.0), 1000.5, CFG))

    def test_missing_data_is_a_no_op(self):
        self.assertIsNone(oe._orb_cost_stop(row(init_stop=None), 1040.0, CFG))
        self.assertIsNone(oe._orb_cost_stop(row(fill_price=None), 1040.0, CFG))
        self.assertIsNone(oe._orb_cost_stop(row(qty=0), 1040.0, CFG))
        self.assertIsNone(oe._orb_cost_stop(row(), None, CFG))


class PaperCostStopTest(unittest.TestCase):
    def setUp(self):
        p = patch.object(bo, 'tick_size', return_value=0.05); p.start(); self.addCleanup(p.stop)

    def order(self, source='auto'):
        from server.models import Order
        return Order(id=1, user_id=1, symbol='X', side='LONG', qty=100, entry=1000.0, stop=950.0, init_stop=950.0,
                     fill_price=1000.0, filled_at=datetime.utcnow() - timedelta(minutes=5), status='open',
                     mode='paper', sim=0, source=source, order_type='limit', be_moved=0)

    def test_paper_orb_winner_that_comes_back_ends_about_flat(self):
        o = self.order()
        self.assertTrue(oe.process_paper(o, 1026.0, CFG))
        self.assertEqual(o.status, 'open')
        self.assertEqual(o.be_moved, 1)
        self.assertGreater(o.stop, 1000.0)
        oe.process_paper(o, 1000.0, CFG)                       # comes all the way back: out at the cost stop
        self.assertEqual(o.status, 'closed')
        self.assertEqual(o.exit_reason, 'stop')
        self.assertGreater(o.exit_price, 1000.0)
        self.assertGreater(o.pnl, -1.0)                       # charges covered: no real loss

    def test_paper_smc_untouched(self):
        o = self.order(source='auto_smc')
        oe.process_paper(o, 1026.0, CFG)
        self.assertEqual(o.stop, 950.0)
        self.assertFalse(o.be_moved)


class LiveCostStopTest(OneBookTest):
    def setUp(self):
        super().setUp()
        oe._COST_STOP_SENT.clear()
        self.fy.default_ltp = 1000.0
        for p in (patch('radar.utils.load_config', return_value=dict(CFG)),
                  patch.object(bo, 'tick_size', return_value=0.05)):
            p.start(); self.addCleanup(p.stop)

    def stop_leg(self, r):
        return self.fy.orders[r.stop_order_id]

    def run_at(self, px):
        with patch.object(oe, '_price_map', return_value={'X': px}):
            self.sync()

    def test_live_stop_leg_moves_at_fyers(self):
        r = self.open_app_long(qty=100, entry=1000.0, stop=950.0)
        self.assertIsNotNone(r.stop_order_id)
        self.assertEqual(r.init_stop, 950.0)                    # captured on the live fill
        self.run_at(1010.0)                                      # +0.2R: nothing yet
        r = self.row(r)
        self.assertFalse(r.be_moved)
        self.assertAlmostEqual(float(self.stop_leg(r)['stopPrice']), 950.0)
        self.run_at(1026.0)                                      # +0.52R: moved, at FYERS and on the row
        r = self.row(r)
        self.assertEqual(r.be_moved, 1)
        trig = float(self.stop_leg(r)['stopPrice'])
        self.assertGreaterEqual(trig, cost_level(1000.0, 100, 'LONG') - 1e-6)
        self.assertAlmostEqual(r.stop, trig, places=2)
        # the stop-limit keeps its protection gap below the new trigger
        leg = self.stop_leg(r)
        if int(leg['type']) == 4:
            self.assertLess(float(leg['limitPrice']), trig)
        n = len(getattr(self.fy, 'modify_calls', []))
        self.run_at(1040.0)                                      # once only
        self.assertEqual(len(getattr(self.fy, 'modify_calls', [])), n)

    def test_live_refusal_keeps_the_old_stop_working(self):
        r = self.open_app_long(qty=100, entry=1000.0, stop=950.0)
        with patch.object(bo, 'modify_stop_leg', side_effect=bo.OrderError('rejected')):
            self.run_at(1026.0)
        r = self.row(r)
        self.assertFalse(r.be_moved)
        self.assertEqual(r.stop, 950.0)
        self.assertIn('COST STOP FAILED', r.note or '')
        self.run_at(1026.0)                                      # retried next pass, and goes through
        self.assertEqual(self.row(r).be_moved, 1)

    def test_user_tighter_stop_is_left_alone(self):
        r = self.open_app_long(qty=100, entry=1000.0, stop=950.0)
        leg = self.stop_leg(r)
        self.fy.user_modify(leg['id'], stopPrice=1015.0, limitPrice=1000.0 if int(leg['type']) == 4 else 0)
        n = len(getattr(self.fy, 'modify_calls', []))
        self.run_at(1030.0)
        self.assertEqual(len(getattr(self.fy, 'modify_calls', [])), n)   # no modify sent
        self.assertAlmostEqual(float(self.stop_leg(r)['stopPrice']), 1015.0)

    def test_live_short(self):
        o = oe._place_auto_order(self.db, self.user, symbol='X', side='SHORT', qty=100, entry=1000.0, stop=1050.0,
                                 target=None, order_type='market', source='auto', margin_used=0.0, note='t', sdata={},
                                 cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 1000.0)
        self.sync()
        r = self.row(o); r.filled_at = datetime.utcnow() - timedelta(seconds=60); self.db.commit()
        self.run_at(974.0)
        r = self.row(r)
        self.assertEqual(r.be_moved, 1)
        trig = float(self.stop_leg(r)['stopPrice'])
        self.assertLessEqual(trig, cost_level(1000.0, 100, 'SHORT') + 1e-6)
        self.assertLess(trig, 1000.0)

    def test_uncertain_reply_is_confirmed_from_the_book(self):
        r = self.open_app_long(qty=100, entry=1000.0, stop=950.0)
        real = bo.modify_stop_leg

        def lost_reply(*a, **k):
            real(*a, **k)                                        # it went through at FYERS...
            raise bo.BrokerUncertain('timeout')                  # ...but the reply was lost
        with patch.object(bo, 'modify_stop_leg', side_effect=lost_reply):
            self.run_at(1026.0)
        r = self.row(r)
        self.assertFalse(r.be_moved)
        self.assertIn(r.id, oe._COST_STOP_SENT)
        n = len(getattr(self.fy, 'modify_calls', []))
        self.run_at(1026.0)                                      # the book shows it took: row follows, no re-send
        r = self.row(r)
        self.assertEqual(r.be_moved, 1)
        self.assertAlmostEqual(r.stop, float(self.stop_leg(r)['stopPrice']), places=2)
        self.assertEqual(len(getattr(self.fy, 'modify_calls', [])), n)
        self.assertNotIn('STOP CHANGED IN FYERS', r.note or '')

    def test_user_edit_landing_just_before_the_modify_wins(self):
        r = self.open_app_long(qty=100, entry=1000.0, stop=950.0)
        leg_id = self.stop_leg(r)['id']
        real = oe.fetch_orderbook_after

        def user_moves_first(app_id, token):
            leg = self.fy.orders[leg_id]                         # the user tightens in FYERS after the pass's book read
            self.fy.user_modify(leg_id, stopPrice=1015.0, limitPrice=1000.0 if int(leg['type']) == 4 else 0)
            return real(app_id, token)
        n = len(getattr(self.fy, 'modify_calls', []))
        with patch.object(oe, 'fetch_orderbook_after', side_effect=user_moves_first):
            self.run_at(1030.0)
        self.assertEqual(len(getattr(self.fy, 'modify_calls', [])), n)   # nothing sent over the user's stop
        self.assertAlmostEqual(float(self.fy.orders[leg_id]['stopPrice']), 1015.0)

    def test_due_check_speeds_up_the_sync(self):
        r = self.open_app_long(qty=100, entry=1000.0, stop=950.0)
        live = self.rows(mode='live')
        with patch.object(oe, '_price_map', return_value={'X': 1010.0}):
            self.assertFalse(oe._cost_stop_due(self.db, self.user, live, CFG))
        with patch.object(oe, '_price_map', return_value={'X': 1026.0}):
            self.assertTrue(oe._cost_stop_due(self.db, self.user, live, CFG))
            self.assertFalse(oe._cost_stop_due(self.db, self.user, live, {'orb_cost_stop_at_r': 0}))

    def test_no_price_no_move(self):
        r = self.open_app_long(qty=100, entry=1000.0, stop=950.0)
        self.run_at(None)
        self.assertFalse(self.row(r).be_moved)


if __name__ == '__main__':
    unittest.main()
