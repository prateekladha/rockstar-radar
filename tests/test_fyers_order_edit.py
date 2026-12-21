"""The owner changes or cancels, from this app, a WAITING order they placed in FYERS (2026-12-21)."""
import asyncio
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from server import broker_orders as bo
from server import order_engine as oe
from server.models import FyersOrderPlan, Order
from server.routers import fyers_orders as fo, trading
from tests.fake_fyers import CANCELLED, WORKING
from tests.test_one_book import BUY, SELL, X, Y, OneBookTest


class FyersOrderEditTest(OneBookTest):
    def setUp(self):
        super().setUp()
        self.limit = 1000.0
        for p in (patch.object(trading, '_risk_limit', side_effect=lambda *a: (self.limit, 1.0, 1e5)),
                  patch.object(oe, '_price_map', return_value={})):
            p.start(); self._patches.append(p)

    def change(self, oid, field, value):
        async def body():
            return {field: value}
        r = asyncio.run(fo.change_fyers_order(oid, field, SimpleNamespace(json=body), user=self.user, db=self.db))
        return (200, r) if isinstance(r, dict) else (r.status_code, json.loads(r.body)['error'])

    def ok(self, oid, field, value):
        code, r = self.change(oid, field, value)
        self.assertEqual(code, 200, r)

    def refused(self, oid, field, value, text):
        before = dict(self.fy.orders[oid]) if oid in self.fy.orders else None
        code, msg = self.change(oid, field, value)
        self.assertNotEqual(code, 200)
        self.assertIn(text, msg)
        if before:
            self.assertEqual(before, self.fy.orders[oid])          # nothing changed at FYERS

    def listed(self):
        return trading.working_orders(user=self.user, db=self.db, mode='live')['items']

    def test_quantity_price_stop_and_target_of_a_waiting_buy_then_the_fill_uses_them(self):
        oid = self.fy.manual_order(Y, BUY, 20, type=1, limit=99.0)
        self.sync()
        [w] = self.listed()
        self.assertEqual(w['editable'], ['qty', 'entry', 'stop', 'target'])
        self.assertTrue(w['stop_auto']); self.assertAlmostEqual(w['stop'], 98.0, delta=0.05)     # the default it would get
        self.ok(oid, 'qty', 30); self.ok(oid, 'entry', 98.5); self.ok(oid, 'stop', 96.0); self.ok(oid, 'target', 105.0)
        self.assertEqual((self.fy.orders[oid]['qty'], self.fy.orders[oid]['limitPrice']), (30, 98.5))
        [w] = self.listed()
        self.assertEqual((w['qty'], w['entry'], w['stop'], w['target'], w.get('stop_auto')), (30, 98.5, 96.0, 105.0, None))
        self.fy.fill(oid, 98.5)
        self.passes(3)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.qty, r.stop, r.target, r.target_locked), (30, 96.0, 105.0, 1))
        self.assertIn('YOUR STOP', r.note)
        [s], [t] = self.fy.by_tag(f'rr{r.id}s'), self.fy.by_tag(f'rr{r.id}t')
        self.assertEqual((s['qty'], s['stopPrice'], t['qty'], t['limitPrice']), (30, 96.0, 30, 105.0))

    def test_a_part_fill_uses_the_owners_stop_too_and_a_short_works_the_same(self):
        oid = self.fy.manual_order(Y, SELL, 20, type=1, limit=101.0)
        self.sync()
        self.ok(oid, 'stop', 104.0)
        self.fy.fill(oid, 101.0, qty=5)
        self.passes(3)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.side, r.qty, r.stop), ('SHORT', 5, 104.0))

    def test_without_a_stop_of_their_own_the_default_stop_is_used_as_before(self):
        oid = self.fy.manual_order(Y, BUY, 20, type=1, limit=100.0)
        self.sync(); self.ok(oid, 'target', 110.0)
        self.fy.fill(oid, 100.0); self.passes(3)
        [r] = self.fyers_rows('Y')
        self.assertAlmostEqual(r.stop, 99.0); self.assertIn('DEFAULT STOP', r.note); self.assertEqual(r.target, 110.0)

    def test_a_stop_order_in_fyers_wins_over_the_saved_stop(self):
        oid = self.fy.manual_order(Y, BUY, 20, type=1, limit=100.0)
        self.sync(); self.ok(oid, 'stop', 96.0)
        self.fy.fill(oid, 100.0)
        sl = self.fy.manual_order(Y, SELL, 20, type=4, stop=97.0, limit=96.0)
        self.passes(3)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.stop, r.stop_order_id), (97.0, sl))

    def test_the_risk_limit_holds_but_smaller_or_tighter_is_always_allowed(self):
        oid = self.fy.manual_order(Y, BUY, 100, type=1, limit=100.0)
        self.sync(); self.ok(oid, 'stop', 90.0)                        # exactly 1,000 at risk
        self.refused(oid, 'qty', 101, 'over your limit')
        self.refused(oid, 'stop', 89.0, 'over your limit')
        self.refused(oid, 'entry', 101.0, 'over your limit')
        self.limit = 10.0
        self.ok(oid, 'qty', 90); self.ok(oid, 'stop', 95.0); self.ok(oid, 'entry', 99.0)

    def test_levels_on_the_wrong_side_and_bad_numbers_are_refused(self):
        oid = self.fy.manual_order(Y, BUY, 10, type=1, limit=100.0)
        self.sync()
        self.refused(oid, 'stop', 100.5, 'must be below'); self.refused(oid, 'target', 99.0, 'must be above')
        for bad in (0, -5, 'x', None, float('nan'), float('inf')):
            self.assertNotEqual(self.change(oid, 'qty', bad)[0], 200)
        self.refused(oid, 'qty', 2.5, 'whole number'); self.refused(oid, 'trigger', 99.0, 'no trigger')
        self.assertEqual(self.change(oid, 'side', 1)[0], 404)

    def test_an_exit_order_can_be_changed_but_never_beyond_what_is_held(self):
        r = self.open_app_long(sym='X', qty=100, entry=100.0, stop=95.0)
        oid = self.fy.manual_order(X, SELL, 50, type=1, limit=110.0)
        self.passes(2)
        [w] = self.listed()
        self.assertEqual((w['kind'], w['editable']), ('exit', ['qty', 'entry']))
        self.ok(oid, 'entry', 112.0); self.ok(oid, 'qty', 60)
        self.refused(oid, 'qty', 101, 'You hold 100'); self.refused(oid, 'stop', 90.0, 'already hold')
        self.passes(3)
        stops = [o for o in self.fy.by_tag(f'rr{r.id}s') if o['status'] == WORKING]
        self.assertGreaterEqual(sum(o['qty'] for o in stops), 40)       # what the owner's order does not cover

    def test_a_stop_limit_trigger_moves_with_its_limit(self):
        oid = self.fy.manual_order(Y, BUY, 10, type=4, stop=105.0, limit=106.0)
        self.sync(); self.ok(oid, 'trigger', 104.0)
        self.assertEqual((self.fy.orders[oid]['stopPrice'], self.fy.orders[oid]['limitPrice']), (104.0, 105.0))
        self.ok(oid, 'qty', 8); self.assertEqual(self.fy.orders[oid]['stopPrice'], 104.0)

    def test_cancel_and_orders_that_must_not_be_touched(self):
        oid = self.fy.manual_order(Y, BUY, 10, type=1, limit=99.0)
        self.sync()
        self.assertEqual(fo.cancel_fyers_order(oid, user=self.user, db=self.db), {'ok': True})
        self.assertEqual(self.fy.orders[oid]['status'], CANCELLED); self.assertEqual(self.listed(), [])
        self.refused(oid, 'qty', 5, 'no longer waiting'); self.refused('999', 'qty', 5, 'not in your FYERS')
        r = self.open_app_long()
        self.refused(self.row(r).stop_order_id, 'qty', 5, 'the platform manages')
        cnc = self.fy.manual_order(Y, BUY, 10, type=1, limit=99.0, product='CNC')
        self.refused(cnc, 'qty', 5, 'plain intraday')
        self.user.trading_mode = 'paper'; self.db.commit()
        self.refused(cnc, 'qty', 5, 'Live mode')

    def test_a_part_filled_order_keeps_its_quantity(self):
        oid = self.fy.manual_order(Y, BUY, 10, type=1, limit=99.0)
        self.fy.fill(oid, 99.0, qty=4)
        self.refused(oid, 'qty', 20, 'already filled')

    def close_out(self, sym, side, qty, px):
        self.fy.fill(self.fy.manual_order(sym, side, qty, type=1, limit=px), px); self.passes(4)
        for r in self.rows(status='closed'):
            r.closed_at = datetime.utcnow() - timedelta(seconds=60)      # past the position-read lag, as in real time
        self.db.commit()

    def test_an_earlier_orders_stop_is_never_used_for_a_later_position(self):
        a = self.fy.manual_order(Y, BUY, 20, type=1, limit=100.0)
        self.sync(); self.ok(a, 'stop', 96.0); self.ok(a, 'target', 130.0)
        self.fy.fill(a, 100.0); self.passes(3); self.age_rows()
        self.close_out(Y, SELL, 20, 101.0)
        self.assertEqual(self.fyers_rows('Y')[0].status, 'closed')
        b = self.fy.manual_order(Y, BUY, 20, type=1, limit=120.0)
        self.fy.ltp[Y] = 120.0
        self.fy.fill(b, 120.0); self.passes(4)
        r = [r for r in self.fyers_rows('Y') if r.status == 'open'][0]
        self.assertAlmostEqual(r.stop, 118.8); self.assertIsNone(r.target)

    def test_the_later_orders_own_stop_is_used_even_if_an_earlier_one_had_none(self):
        a = self.fy.manual_order(Y, BUY, 20, type=1, limit=100.0)
        self.fy.fill(a, 100.0); self.passes(3); self.age_rows(); self.close_out(Y, SELL, 20, 101.0)
        b = self.fy.manual_order(Y, BUY, 20, type=1, limit=99.0)
        self.sync(); self.ok(b, 'stop', 97.0); self.fy.fill(b, 99.0); self.passes(4)
        self.assertEqual([r.stop for r in self.fyers_rows('Y') if r.status == 'open'], [97.0])

    def test_two_orders_filled_together_take_the_nearer_stop(self):
        a, b = (self.fy.manual_order(Y, BUY, 10, type=1, limit=100.0) for _ in range(2))
        self.sync(); self.ok(a, 'stop', 96.0); self.ok(b, 'stop', 97.0)
        self.fy.fill(a, 100.0); self.fy.fill(b, 100.0); self.passes(3)
        self.assertEqual([(r.qty, r.stop) for r in self.fyers_rows('Y')], [(20, 97.0)])

    def open_stops(self):
        return [(r.qty, r.stop) for r in self.fyers_rows('Y') if r.status == 'open']

    def test_the_same_price_and_size_bought_again_keeps_the_new_orders_stop(self):
        for own_first in (None, 90.0):
            with self.subTest(first_stop=own_first):
                self.tearDown(); self.setUp()
                a = self.fy.manual_order(Y, BUY, 20, type=1, limit=100.0)
                if own_first:
                    self.ok(a, 'stop', own_first)
                self.fy.fill(a, 100.0); self.passes(3); self.age_rows(); self.close_out(Y, SELL, 20, 101.0)
                b = self.fy.manual_order(Y, BUY, 20, type=1, limit=100.0)
                self.ok(b, 'stop', 99.8); self.fy.fill(b, 100.0); self.passes(4)
                self.assertEqual(self.open_stops(), [(20, 99.8)])

    def test_a_second_trade_made_of_two_orders(self):
        for own, want in ((97.0, 97.0), (None, 99.0)):
            with self.subTest(own=own):
                self.tearDown(); self.setUp()
                a = self.fy.manual_order(Y, BUY, 10, type=1, limit=100.0)
                self.ok(a, 'stop', 90.0)
                self.fy.fill(a, 100.0); self.passes(3); self.age_rows(); self.close_out(Y, SELL, 10, 101.0)
                two = [self.fy.manual_order(Y, BUY, 5, type=1, limit=100.0) for _ in range(2)]
                for b in two:
                    if own:
                        self.ok(b, 'stop', own)
                for b in two:
                    self.fy.fill(b, 100.0)
                self.passes(4)
                self.assertEqual(self.open_stops(), [(10, want)])

    def test_part_sold_before_it_is_taken_over_never_ends_with_a_wider_stop(self):
        for own, want in ((99.5, 99.5), (96.0, 99.0)):      # nearer than the default: kept; wider: default, and said so
            with self.subTest(own=own):
                self.tearDown(); self.setUp()
                a = self.fy.manual_order(Y, BUY, 10, type=1, limit=100.0)
                self.ok(a, 'stop', own); self.fy.fill(a, 100.0)
                self.fy.fill(self.fy.manual_order(Y, SELL, 4, type=1, limit=100.5), 100.5)
                self.passes(4)
                self.assertEqual(self.open_stops(), [(6, want)])
                self.assertEqual('was NOT used' in str(self.alerts.call_args_list), own == 96.0)

    def test_an_exit_order_the_platform_took_over_does_not_block_the_other(self):
        self.fy.manual(Y, BUY, 100, 100.0)
        sl = self.fy.manual_order(Y, SELL, 100, type=4, stop=99.0, limit=98.0)
        self.passes(3)
        self.assertEqual(self.fyers_rows('Y')[0].stop_order_id, sl)
        t = self.fy.manual_order(Y, SELL, 50, type=1, limit=110.0)
        self.ok(t, 'qty', 60); self.refused(t, 'qty', 101, 'You hold 100')

    def test_a_limit_beside_a_managed_target_counts_it(self):
        self.fy.manual(Y, BUY, 100, 100.0)
        self.fy.manual_order(Y, SELL, 50, type=1, limit=110.0)
        self.passes(3)
        self.assertIsNotNone(self.fyers_rows('Y')[0].target_order_id)      # taken over as the target
        t = self.fy.manual_order(Y, SELL, 50, type=1, limit=112.0)
        self.refused(t, 'qty', 60, "own target covers"); self.ok(t, 'qty', 30)

    def test_a_limit_beside_the_platforms_own_target_counts_it(self):
        self.open_app_long(sym='X', qty=100, entry=100.0, stop=95.0, target=110.0)
        t = self.fy.manual_order(X, SELL, 50, type=1, limit=112.0)
        self.passes(3)
        self.refused(t, 'qty', 100, "own target covers 50")

    def test_a_reversed_account_never_keeps_the_old_stop_and_the_new_side_gets_its_own(self):
        for buy, sell, entry, tgt, own in ((BUY, SELL, 100.0, 110.0, 112.0), (SELL, BUY, 100.0, 90.0, 88.0)):
            with self.subTest(side=buy):
                self.tearDown(); self.setUp()
                self.fy.manual(Y, buy, 100, entry)
                a = self.fy.manual_order(Y, sell, 50, type=1, limit=tgt)
                self.passes(3); self.age_rows()
                b = self.fy.manual_order(Y, sell, 50, type=1, limit=own)
                self.passes(3)
                self.fy.user_modify(b, qty=100)                        # raised in the FYERS app itself
                self.fy.ltp[Y] = own; self.fy.fill(a); self.fy.fill(b)
                old = self.fyers_rows('Y')[0].id
                self.passes(3)
                self.assertEqual(self.row(self.fyers_rows('Y')[0]).status, 'closed')
                self.assertEqual([o for o in self.fy.by_tag(f'rr{old}s') if o['status'] == WORKING], [])
                self.assertIn('position the other way', str(self.alerts.call_args_list))
                for r in self.rows(status='closed'):
                    r.closed_at = datetime.utcnow() - timedelta(seconds=60)
                self.db.commit(); self.passes(4)
                [n] = [r for r in self.fyers_rows('Y') if r.status == 'open']
                self.assertEqual((n.side, n.qty), ('SHORT' if buy == BUY else 'LONG', 50))
                [leg] = [o for o in self.fy.working() if o['type'] in (3, 4)]
                self.assertEqual((leg['side'], leg['qty']), (buy, 50))         # the new side's own stop

    def test_an_opposite_cover_order_never_makes_a_position_look_reversed(self):
        r = self.open_app_long(sym='X', qty=100, entry=100.0, stop=95.0, target=110.0)
        self.fy.fill(self.row(r).target_order_id, 110.0, qty=40)             # our own target is part-filled: 60 are held
        self.fy.manual(X, SELL, 200, 100.0, product='CO')
        self.passes(5)
        r = self.row(r)
        self.assertEqual((r.status, r.stop), ('open', 95.0))
        self.assertTrue([o for o in self.fy.by_tag(f'rr{r.id}s') if o['status'] == WORKING])

    def test_a_cover_order_seen_by_only_one_of_the_two_reads_changes_nothing(self):
        # FYERS's order book and positions are separate reads: one can show a cover order's fill before the other.
        for side, stop in ((BUY, 95.0), (SELL, 105.0)):
            for co in (50, 100, 200):
                for part in (0, 40):
                    for late in ('positions', 'orderbook'):
                        with self.subTest(side=side, co=co, part=part, late=late):
                            self.tearDown(); self.setUp()
                            self.fy.manual(X, side, 100, 100.0)
                            self.fy.manual_order(X, -side, 100, type=4, stop=stop, limit=stop)
                            self.passes(3); self.age_rows()
                            r = self.fyers_rows('X')[0]
                            if part:
                                self.fy.fill(r.stop_order_id, stop, qty=part)
                            old = getattr(self.fy, late)()
                            self.fy.manual(X, side, co, 100.0, product='CO')
                            with patch.object(self.fy, late, return_value=old):
                                self.sync()                                   # one mismatched pass
                            self.passes(2)
                            r = self.row(r)
                            self.assertEqual((r.status, r.stop), ('open', stop))
                            self.assertEqual(self.fy.orders[r.stop_order_id]['status'], WORKING)

    def test_an_unreadable_position_beside_a_cover_order_changes_nothing(self):
        for reply in ('error', 'empty'):
            with self.subTest(reply=reply):
                self.tearDown(); self.setUp()
                r = self.open_app_long(sym='X', qty=100, entry=100.0, stop=95.0)
                self.fy.manual(X, BUY, 50, 100.0, product='CO')
                self.fy.fill(self.row(r).stop_order_id, 95.0, qty=40)
                with patch.object(self.fy, 'positions', return_value={'s': 'error', 'message': 'x'} if reply == 'error'
                                  else {'s': 'ok', 'netPositions': []}):
                    self.passes(5)
                r = self.row(r)
                self.assertEqual(r.status, 'open')
                self.assertEqual(self.fy.orders[r.stop_order_id]['status'], WORKING)

    def test_a_saved_stop_the_order_was_moved_past_is_not_used(self):
        oid = self.fy.manual_order(Y, BUY, 10, type=1, limit=100.0)
        self.ok(oid, 'stop', 95.0); self.fy.user_modify(oid, limitPrice=94.0)
        self.fy.ltp[Y] = 94.0; self.fy.fill(oid, 94.0); self.passes(3)
        [r] = self.fyers_rows('Y')
        self.assertAlmostEqual(r.stop, 93.05, delta=0.06); self.assertIn('DEFAULT STOP', r.note)
        self.assertIn('was NOT used', str(self.alerts.call_args_list))

    def test_a_failed_cancel_on_a_reversed_account_is_retried(self):
        self.fy.manual(Y, BUY, 100, 100.0)
        sl = self.fy.manual_order(Y, SELL, 100, type=4, stop=95.0, limit=94.0)       # the owner's own stop, no app tag
        a = self.fy.manual_order(Y, SELL, 50, type=1, limit=110.0)
        self.passes(3); self.age_rows()
        self.assertEqual(self.fyers_rows('Y')[0].stop_order_id, sl)
        self.fy.fill(a, 110.0); self.fy.fill(self.fy.manual_order(Y, SELL, 100, type=1, limit=112.0), 112.0)
        real, calls = self.fy.cancel_order, []

        def cancel(data):
            calls.append(data['id'])
            if len(calls) <= 3:
                raise ConnectionError('reset')
            return real(data)
        self.fy.cancel_order = cancel
        for _ in range(6):                                   # as the engine's tick: rows closed today are swept too
            bo._PNL_CACHE.clear()
            oe._sync_live(self.db, self.user, self.rows(mode='live')); self.db.commit()
        self.assertEqual(self.fy.orders[sl]['status'], CANCELLED)
        self.assertEqual([r.status for r in self.fyers_rows('Y') if r.stop_order_id == sl], ['closed'])

    def test_adding_beyond_a_locked_profit_stop_never_suggests_loosening_it(self):
        self.open_app_long(sym='X', qty=10, entry=100.0, stop=110.0)
        oid = self.fy.manual_order(X, BUY, 10, type=1, limit=108.0)
        self.refused(oid, 'entry', 107.0, 'cancel this order instead'); self.ok(oid, 'qty', 5)

    def test_exit_orders_together_never_exceed_the_holding(self):
        self.open_app_long(sym='X', qty=100)
        a, b = (self.fy.manual_order(X, SELL, 50, type=1, limit=110.0) for _ in range(2))
        self.refused(a, 'qty', 51, 'exit orders cover 50'); self.ok(a, 'qty', 40); self.ok(b, 'qty', 60)

    def test_adding_to_a_position_is_measured_to_that_positions_stop(self):
        self.open_app_long(sym='X', qty=10, entry=100.0, stop=80.0)
        oid = self.fy.manual_order(X, BUY, 10, type=1, limit=99.0)
        self.refused(oid, 'qty', 53, 'over your limit'); self.ok(oid, 'qty', 52); self.ok(oid, 'qty', 5)

    def test_a_stop_entry_is_checked_against_its_trigger(self):
        oid = self.fy.manual_order(Y, BUY, 10, type=4, stop=105.0, limit=106.55)
        self.sync()
        [w] = self.listed()
        self.assertLess(w['stop'], 105.0)
        self.refused(oid, 'stop', 106.0, 'must be below'); self.ok(oid, 'target', 106.0); self.ok(oid, 'stop', 104.0)

    def test_the_entry_cannot_be_moved_past_the_saved_stop_or_target(self):
        oid = self.fy.manual_order(Y, BUY, 10, type=1, limit=100.0)
        self.ok(oid, 'target', 101.0); self.ok(oid, 'stop', 98.0)
        self.refused(oid, 'entry', 103.0, 'target'); self.refused(oid, 'entry', 97.0, 'stop')
        s = self.fy.manual_order(X, BUY, 10, type=4, stop=100.0, limit=101.0)
        self.ok(s, 'target', 104.0); self.refused(s, 'trigger', 105.0, 'target')

    def test_a_price_that_rounds_to_zero_is_refused(self):
        oid = self.fy.manual_order(Y, BUY, 10, type=1, limit=100.0)
        for f in ('entry', 'stop', 'target'):
            self.refused(oid, f, 0.001, 'above zero')

    def test_a_quantity_change_never_sends_a_price_back(self):
        oid = self.fy.manual_order(Y, BUY, 10, type=1, limit=100.0)
        self.ok(oid, 'qty', 9)
        self.assertNotIn('limitPrice', self.fy.modify_calls[-1])

    def test_two_logins_on_one_account(self):
        from server.models import User
        other = User(email='o@x', name='O', trading_mode='live', household_id=1); self.db.add(other); self.db.commit()
        oid = self.fy.manual_order(Y, BUY, 10, type=1, limit=100.0)
        self.ok(oid, 'stop', 98.0); me, self.user = self.user, other
        self.ok(oid, 'stop', 97.0); self.user = me
        self.assertEqual(sorted(p.stop for p in self.db.query(FyersOrderPlan).all()), [97.0, 98.0])
        leg = self.fy.manual_order(X, SELL, 10, type=4, stop=95.0, limit=94.0)
        self.db.add(Order(user_id=other.id, symbol='X', side='LONG', qty=10, entry=100.0, stop=95.0, status='open', mode='live',
                          stop_order_id=leg)); self.db.commit()
        self.refused(leg, 'qty', 5, 'the platform manages')

    def test_cover_orders_are_view_only(self):
        self.fy.manual_order(Y, BUY, 10, type=1, limit=99.0, product='CO')
        self.sync()
        self.assertFalse(self.listed()[0]['editable'])

    def test_another_users_saved_stop_is_never_used(self):
        self.db.add(FyersOrderPlan(broker_order_id='1001', user_id=999, stop=50.0)); self.db.commit()
        oid = self.fy.manual_order(Y, BUY, 20, type=1, limit=100.0)
        self.assertEqual(oid, '1001')
        self.fy.fill(oid, 100.0); self.passes(3)
        self.assertAlmostEqual(self.fyers_rows('Y')[0].stop, 99.0)


del OneBookTest
if __name__ == '__main__':
    unittest.main()
