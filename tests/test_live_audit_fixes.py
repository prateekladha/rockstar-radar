"""LIVE SYNC audit (2026-12-18) - one asserting test per confirmed defect, against the scriptable fake FYERS
(tests/fake_fyers.py) and the one-book harness of tests/test_one_book.py. Register ids in the class names:
L-B (adoption / merge entry price), L-A1..L-A8, L-C."""
from datetime import datetime, timedelta
from unittest.mock import patch

from server import broker_orders as bo
from server import order_engine as oe
from server.models import Order
from tests.fake_fyers import CANCELLED, WORKING
from tests.test_one_book import OneBookTest, X, Y, BUY, SELL


class AuditBase(OneBookTest):
    def setUp(self):
        super().setUp()
        oe._PARITY_SEEN.clear()

    def all_passes(self, n=1):
        """Engine passes over EVERY live row (closed ones too, as tick() hands them over for the sweep)."""
        for _ in range(n):
            bo._PNL_CACHE.clear()
            oe._sync_live(self.db, self.user, self.rows(mode='live'))
            self.db.commit()

    def age_closed(self, minutes=5):
        # Never backdated across IST midnight: run just after 00:00 IST, an earlier round trip must still be TODAY's.
        from datetime import timezone
        from radar.utils import IST, now_ist
        t = now_ist().date()
        day0 = datetime(t.year, t.month, t.day, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)
        for r in self.rows(status='closed'):
            r.closed_at = max(datetime.utcnow() - timedelta(minutes=minutes), day0 + timedelta(seconds=2))
            if r.filled_at:
                r.filled_at = max(datetime.utcnow() - timedelta(minutes=minutes + 5), day0 + timedelta(seconds=1))
        self.db.commit()

    def texts(self):
        return [str(c.args[-1]) for c in self.alerts.call_args_list]

    def fy_realized(self, sym):
        self.fy.report_pnl = True
        bo._PNL_CACHE.clear()
        return bo.broker_pnl_snapshot('A', 'T')['eq_per_symbol'][sym]['realized']

    def app_order(self, sym='X', side='LONG', qty=10, entry=100.0, stop=95.0, target=None):
        o = oe._place_auto_order(self.db, self.user, symbol=sym, side=side, qty=qty, entry=entry, stop=stop,
                                 target=target, order_type='market', source='auto', margin_used=0.0,
                                 note='t', sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        return o


# ----------------------------------------------------------------------------------------------------------------
# L-B: the entry price of an adopted / merged position (the owner's BHARTIARTL / POLICYBZR errors)
# ----------------------------------------------------------------------------------------------------------------
class LB_EntryPriceTest(AuditBase):
    def test_B1_adoption_after_an_earlier_round_trip_uses_the_new_lots_own_price(self):
        self.fy.ltp[Y] = 1000.0
        self.fy.manual(Y, BUY, 100, 1000.0)
        self.all_passes(3); self.age_rows()
        [r1] = self.fyers_rows('Y')
        self.assertEqual((r1.fill_price, r1.entry), (1000.0, 1000.0))
        self.fy.ltp[Y] = 1010.0
        self.fy.manual(Y, SELL, 100, 1010.0)
        self.all_passes(4)
        r1 = self.row(r1)
        self.assertEqual((r1.status, r1.exit_price, r1.pnl), ('closed', 1010.0, 1000.0))
        self.age_closed()
        self.fy.ltp[Y] = 1020.0
        self.fy.manual(Y, BUY, 100, 1020.0)
        self.all_passes(4); self.age_rows()
        [r2] = [r for r in self.fyers_rows('Y') if r.status == 'open']
        # FYERS's day buy average is 1010 (it blends the first buy); the 100 shares now held cost 1020.
        self.assertEqual((r2.qty, r2.entry, r2.fill_price), (100, 1020.0, 1020.0))
        self.assertNotIn('APPROXIMATE', r2.note or '')
        self.assertEqual(r2.stop, 1009.8)                      # 1% (ATR unknown) below the TRUE entry
        self.fy.manual(Y, SELL, 100, 1020.0)                   # closed at its own entry price: this trade made 0
        self.all_passes(5)
        rows = self.fyers_rows('Y')
        self.assertEqual(sorted((r.fill_price, r.exit_price, r.pnl) for r in rows),
                         [(1000.0, 1010.0, 1000.0), (1020.0, 1020.0, 0.0)])
        self.assertTrue(all('approximate' not in (r.note or '').lower() for r in rows))
        self.assertEqual(sum(r.pnl for r in rows), self.fy_realized('Y'))       # I2: rows = FYERS realised (1000)
        self.assertFalse([t for t in self.texts() if 'FYERS shows' in t])       # and no parity alarm
        self.assertEqual(self.fy.tradebook_calls, 2)           # I4: one trade-book read per adoption, nowhere else

    def test_B2_merge_after_an_earlier_app_round_trip_averages_only_the_shares_held(self):
        o1 = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=105.0)
        self.fy.fill(o1.target_order_id, 105.0)
        self.all_passes(3)
        o1 = self.row(o1)
        self.assertEqual((o1.status, o1.pnl), ('closed', 50.0))
        self.age_closed()
        self.fy.ltp[X] = 110.0
        o2 = self.open_app_long(qty=10, entry=110.0, stop=105.0)
        self.fy.manual(X, BUY, 10, 112.0)
        self.all_passes(4)
        o2 = self.row(o2)
        # FYERS's day average is 107.33 (it blends the closed 10 @ 100); the 20 held cost (110 + 112) / 2.
        self.assertEqual((o2.status, o2.qty), ('open', 20))
        self.assertAlmostEqual(o2.fill_price, 111.0, places=6)
        self.assertNotIn('APPROXIMATE', o2.note or '')
        self.fy.ltp[X] = 111.0
        self.fy.report_pnl = True; bo._PNL_CACHE.clear()
        with patch.object(oe, '_tradebook_relief', return_value=None):
            day = oe._day_pnl(self.db, self.user, {'X': 111.0})
        rows_total = (o1.pnl or 0) + (111.0 - o2.fill_price) * 20
        self.assertAlmostEqual(rows_total, 50.0, places=6)     # truth: +50 realised, 0 unrealised
        self.assertAlmostEqual(day, 50.0, places=6)            # min(rows, FYERS 50.1): the rows no longer overstate

    def test_B2b_merge_after_a_part_close_rebases_the_booked_part_like_fyers(self):
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        self.fy.fill(o.target_order_id, 110.0, qty=4)          # 4 of the 10 sold at the target
        self.fy.orders[o.target_order_id]['status'] = CANCELLED    # ...the rest of that target is cancelled
        self.all_passes(2)
        o = self.row(o)
        self.assertEqual((o.booked_qty, o.booked_pnl), (4, 40.0))
        self.fy.manual(X, BUY, 10, 112.0)
        self.all_passes(5)
        o = self.row(o)
        self.assertEqual((o.qty, o.booked_qty), (20, 4))
        self.assertAlmostEqual(o.fill_price, 106.0, places=6)  # 20 bought: 10 @ 100 + 10 @ 112
        self.assertAlmostEqual(o.booked_pnl, 16.0, places=6)   # FYERS: 4 x (110 - 106)
        self.assertNotIn('P&L BASIS', o.note or '')

    def test_B3_a_loss_is_not_counted_twice_and_the_stop_is_not_put_next_to_the_price(self):
        # hand: buy 100 @ 1020, sell 100 @ 1000 (-2,000), buy 100 @ 1000 again. FYERS's day average: 1010.
        self.fy.ltp[Y] = 1020.0
        self.fy.manual(Y, BUY, 100, 1020.0)
        self.all_passes(3); self.age_rows()
        self.fy.ltp[Y] = 1000.0
        self.fy.manual(Y, SELL, 100, 1000.0)
        self.all_passes(4)
        self.age_closed()
        self.fy.manual(Y, BUY, 100, 1000.0)
        self.all_passes(4); self.age_rows()
        rows = sorted(self.fyers_rows('Y'), key=lambda r: r.id)
        self.assertEqual([(r.status, r.fill_price, r.exit_price, r.pnl) for r in rows],
                         [('closed', 1020.0, 1000.0, -2000.0), ('open', 1000.0, None, None)])
        r2 = rows[1]
        self.assertEqual(r2.stop, 990.0)                       # 1% below the true entry - not 999 (0.1% from the price)
        self.assertEqual(self.fy.orders[r2.stop_order_id]['stopPrice'], 990.0)
        self.fy.report_pnl = True; bo._PNL_CACHE.clear()
        with patch.object(oe, '_tradebook_relief', return_value=None):      # the relief unavailable
            day = oe._day_pnl(self.db, self.user, {'Y': 1000.0}, limit=-3000.0)
        self.assertEqual(day, -2000.0)                         # was -3,000: a false breach of the daily loss limit

    def _unproven_adoption(self):
        """A hand round trip that never became a row (inside one pass), then a hand buy that is adopted."""
        self.fy.manual(Y, BUY, 10, 90.0); self.fy.manual(Y, SELL, 10, 95.0)
        self.fy.ltp[Y] = 100.0
        self.fy.manual(Y, BUY, 10, 100.0)
        self.all_passes(2)                                     # two sightings: adopted on the second, as always

    def test_unproven_lot_is_still_adopted_at_once_flagged_and_its_stop_comes_from_the_last_price(self):
        self._unproven_adoption()
        [r] = self.fyers_rows('Y')                             # I3: not delayed by the pricing
        self.assertEqual((r.status, r.qty, r.fill_price), ('open', 10, 95.0))     # FYERS's day buy average
        self.assertIn('ENTRY APPROXIMATE: FYERS day average', r.note)
        self.assertEqual(r.stop, 99.0)                         # 1% below the LAST price (100), not below 95
        self.assertEqual(self.fy.tradebook_calls, 0)           # nothing to prove: the trade book is not read
        self.assertTrue([t for t in self.texts() if 'approximate' in t.lower()])
        self.all_passes(2)
        self.assertEqual(self.fy.orders[self.row(r).stop_order_id]['stopPrice'], 99.0)

    def test_the_approximate_flag_survives_the_close(self):
        self._unproven_adoption()
        [r] = self.fyers_rows('Y')
        self.all_passes(2); self.age_rows()
        self.fy.manual(Y, SELL, 10, 100.0)
        self.all_passes(4)
        r = self.row(r)
        self.assertEqual(r.status, 'closed')
        self.assertIn('ENTRY APPROXIMATE', r.note)

    def test_a_pricing_failure_never_blocks_the_adoption(self):
        self.fy.ltp[Y] = 200.0
        self.fy.manual(Y, BUY, 50, 200.0)
        with patch.object(oe, '_lot_cost', side_effect=RuntimeError('boom')):
            self.all_passes(2)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.status, r.qty, r.fill_price), ('open', 50, 200.0))
        self.assertIn('ENTRY APPROXIMATE', r.note)

    def test_an_unreadable_trade_book_still_proves_the_lot_from_the_order_book(self):
        self.fy.ltp[Y] = 200.0
        self.fy.manual(Y, BUY, 50, 200.0)
        with patch.object(bo, 'fetch_trade_averages', side_effect=bo.OrderError('down')):
            self.all_passes(2)
        [r] = self.fyers_rows('Y')
        self.assertEqual(r.fill_price, 200.0)
        self.assertNotIn('APPROXIMATE', r.note or '')

    def test_true_prices_come_from_the_trade_book(self):
        self.fy.truncate_traded_price = True
        self.fy.ltp[Y] = 3125.0
        oid = self.fy.manual_order(Y, BUY, 3, type=1, limit=3125.0)
        self.fy.fill(oid, 3124.90, qty=1); self.fy.fill(oid, 3125.00, qty=2)
        self.all_passes(2)
        [r] = self.fyers_rows('Y')
        self.assertAlmostEqual(r.fill_price, (3124.90 + 2 * 3125.00) / 3, places=6)   # the order book says 3124.96

    def test_a_truncated_order_book_price_does_not_make_a_later_lot_approximate(self):
        # Hand buy 300 = 100 @ 99.99 + 200 @ 100.00 in ONE order (true 99.99667; the order book says 99.99 - 2 rupees
        # short over 300 shares), adopted, sold by hand; then a hand buy of 10 @ 99. On the order book's prices alone
        # the new lot would cost 98.80 - below anything that traded - so the proof must be made on the trade book's.
        self.fy.truncate_traded_price = True
        self.fy.ltp[Y] = 100.0
        oid = self.fy.manual_order(Y, BUY, 300, type=1, limit=100.0)
        self.fy.fill(oid, 99.99, qty=100); self.fy.fill(oid, 100.00, qty=200)
        self.all_passes(3); self.age_rows()
        [r1] = self.fyers_rows('Y')
        true = (100 * 99.99 + 200 * 100.00) / 300
        self.assertAlmostEqual(r1.fill_price, true, places=6)
        self.fy.ltp[Y] = 101.0
        self.fy.manual(Y, SELL, 300, 101.0)
        self.all_passes(4); self.age_closed()
        self.assertEqual(self.row(r1).status, 'closed')
        self.fy.ltp[Y] = 99.0
        self.fy.manual(Y, BUY, 10, 99.0)
        self.all_passes(4)
        [r2] = [r for r in self.fyers_rows('Y') if r.status == 'open']
        self.assertAlmostEqual(r2.fill_price, 99.0, places=6)
        self.assertNotIn('APPROXIMATE', r2.note or '')

    def test_a_row_adopted_before_the_fix_makes_later_lots_unproven(self):
        self.fy.ltp[Y] = 1000.0
        self.fy.manual(Y, BUY, 100, 1000.0)
        self.all_passes(3); self.age_rows()
        [r1] = self.fyers_rows('Y')
        self.fy.manual(Y, SELL, 100, 1010.0)
        self.all_passes(4)
        r1 = self.row(r1); r1.price_flags = None; self.db.commit()       # as a row written by the old code
        self.age_closed()
        self.fy.ltp[Y] = 1020.0
        self.fy.manual(Y, BUY, 100, 1020.0)
        self.all_passes(4)
        [r2] = [r for r in self.fyers_rows('Y') if r.status == 'open']
        self.assertEqual(r2.fill_price, 1010.0)                # FYERS's day average, said so
        self.assertIn('ENTRY APPROXIMATE', r2.note)
        self.assertEqual(r2.stop, 1009.8)                      # from the last price (1020)
        return r1, r2

    def test_parity_check_covers_a_hand_traded_stock_once_it_is_flat_with_every_row_closed(self):
        r1, r2 = self.test_a_row_adopted_before_the_fix_makes_later_lots_unproven()
        self.fy.report_pnl = True
        self.all_passes(3)
        self.assertFalse([t for t in self.texts() if 'FYERS shows' in t])       # a row is still open: not compared
        self.age_rows()
        self.fy.manual(Y, SELL, 100, 1020.0)
        self.all_passes(4)
        self.assertEqual(self.row(r2).status, 'closed')
        self.age_closed()
        self.all_passes(3)                                     # two fresh snapshots after the last close
        rows = self.fyers_rows('Y')
        self.assertNotEqual(round(sum(r.pnl for r in rows), 2), 1000.0)         # the approximate entry shows...
        told = [t for t in self.texts() if 'FYERS shows' in t]
        self.assertEqual(len(told), 1)                                          # ...and the user is told, once
        self.assertIn('1000.00', told[0])

    def test_parity_check_stays_quiet_when_some_hand_fills_are_on_no_row(self):
        self._unproven_adoption()                              # a 10 @ 90 -> 95 round trip is on no row
        self.all_passes(2); self.age_rows()
        self.fy.report_pnl = True
        self.fy.manual(Y, SELL, 10, 100.0)
        self.all_passes(4); self.age_closed(); self.all_passes(3)
        self.assertFalse([t for t in self.texts() if 'FYERS shows' in t])


# ----------------------------------------------------------------------------------------------------------------
# L-A1: a part-filled leg must be booked once, also when the exit is retried
# ----------------------------------------------------------------------------------------------------------------
class LA1_BookedOnceTest(AuditBase):
    def test_P5_part_filled_target_is_booked_once_when_the_exit_is_retried(self):
        self.fy.auto_fill_market = True
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        tgt = o.target_order_id
        self.fy.fill(tgt, 110.0, qty=4)                        # target part-filled 4/10
        self.all_passes(1)
        r = self.row(o)
        self.fy.fail_next = ['never_arrives']                  # the market exit is lost before it reaches FYERS
        oe._exit_live(self.db, self.user, 'A', 'T', r, 'manual'); self.db.commit()
        r = self.row(o)
        self.assertEqual((r.booked_qty, r.booked_pnl, self.fy.net(X)), (4, 40.0, 6))
        self.assertIn(tgt, (r.booked_order_ids or '').split(','))              # durable: survives a restart
        r.exit_sent_at = datetime.utcnow() - timedelta(seconds=120)             # the 90 s grace passes
        self.db.commit()
        self.all_passes(4)
        r = self.row(o)
        self.assertEqual((r.status, r.booked_qty, r.pnl), ('closed', 4, 40.0))  # 4 @ 110 + 6 @ 100; was 8 / +80
        self.assertEqual(self.fy.net(X), 0)                                     # nothing left unprotected at FYERS
        self.assertEqual(self.fy.working(), [])

    def test_a_filled_leg_already_booked_is_not_adopted_again_by_its_tag(self):
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        tgt = o.target_order_id
        self.fy.fill(tgt, 110.0, qty=4)
        self.fy.orders[tgt]['qty'] = 4; self.fy.orders[tgt]['status'] = 2       # shown FILLED for 4
        r = self.row(o)
        oe._drop_leg(r, 'target_order_id', bo.fetch_orderbook('A', 'T')); self.db.commit()
        self.assertEqual((r.booked_qty, r.target_order_id), (4, None))
        self.all_passes(2)
        r = self.row(o)
        self.assertNotEqual(r.target_order_id, tgt)            # a NEW target for the 6 left, not the booked one again
        self.assertEqual((r.status, r.booked_qty, self.fy.orders[r.target_order_id]['qty']), ('open', 4, 6))


# ----------------------------------------------------------------------------------------------------------------
# L-A2: the order socket never writes a row; it asks for an immediate poll
# ----------------------------------------------------------------------------------------------------------------
class LA2_SocketTest(AuditBase):
    def test_P8b_socket_fill_changes_nothing_on_the_row_and_the_poll_takes_fyers_size_and_price(self):
        from server.order_ws import apply_order_event
        o = self.app_order(qty=10, entry=100.0, stop=95.0)
        e = self.fy.by_tag(f'rr{o.id}')[0]
        self.fy.orders[e['id']]['qty'] = 6                     # FYERS has the order at 6 (a size change not saved here)
        self.fy.fill(e['id'], 103.0)
        apply_order_event(self.db, self.user, 'A', 'T', {'id': e['id'], 'status': 2, 'qty': 6, 'filledQty': 6})
        r = self.row(o)
        self.assertEqual((r.status, r.qty, r.fill_price), ('pending', 10, None))
        self.assertIn(self.user.id, oe._BOOK_URGENT)           # ...the very next pass syncs this user
        self.all_passes(3)
        r = self.row(o)
        self.assertEqual((r.status, r.qty, r.fill_price), ('open', 6, 103.0))
        self.assertEqual([(x['qty'], x['status']) for x in self.fy.by_tag(f'rr{o.id}s')], [(6, WORKING)])

    def test_P8a_fill_price_is_the_trade_books_true_average_also_when_the_socket_spoke_first(self):
        from server.order_ws import apply_order_event
        self.fy.truncate_traded_price = True
        o = self.app_order(qty=3, entry=100.0, stop=95.0)
        e = self.fy.by_tag(f'rr{o.id}')[0]
        self.fy.fill(e['id'], 3124.90, qty=1); self.fy.fill(e['id'], 3125.00, qty=2)
        apply_order_event(self.db, self.user, 'A', 'T', {'id': e['id'], 'status': 2, 'qty': 3, 'filledQty': 3,
                                                          'tradedPrice': self.fy.orders[e['id']]['tradedPrice']})
        self.all_passes(2)
        self.assertAlmostEqual(self.row(o).fill_price, (3124.90 + 2 * 3125.00) / 3, places=6)

    def test_socket_leg_fill_only_cancels_the_sibling_and_the_poll_books_the_real_price(self):
        from server.order_ws import apply_order_event
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        sid, tid = o.stop_order_id, o.target_order_id
        self.fy.trigger_stop(sid); self.fy.fill(sid, 94.4)
        oe._BOOK_URGENT.clear()
        apply_order_event(self.db, self.user, 'A', 'T', {'id': sid, 'status': 2, 'qty': 10, 'filledQty': 10,
                                                          'tradedPrice': 95.0})
        r = self.row(o)
        self.assertEqual((r.status, r.exit_price, r.stop_order_id, r.target_order_id), ('open', None, sid, tid))
        self.assertEqual(self.fy.orders[tid]['status'], CANCELLED)              # OCO at once, nothing left to reverse
        self.assertIn(self.user.id, oe._BOOK_URGENT)
        self.all_passes(1)
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason, r.exit_price, r.pnl), ('closed', 'stop', 94.4, -56.0))


class LA2_SocketOcoLagTest(AuditBase):
    def _lag(self, oid, reads):
        real = self.fy.orderbook
        left = [reads]

        def ob():
            r = real()
            if left[0] > 0:
                left[0] -= 1
                for v in r['orderBook']:
                    if v['id'] == oid:
                        v['filledQty'], v['status'], v['tradedPrice'] = 0, WORKING, 0
            return r
        self.fy.orderbook = ob

    def tick_like(self):
        bo._PNL_CACHE.clear()
        rows = [o for o in self.rows(mode='live') if o.status in ('pending', 'open')] + \
            [o for o in oe._closed_rows_to_sweep(self.db) if o.user_id == self.user.id]
        oe._sync_live(self.db, self.user, rows); self.db.commit()

    def test_R1b_socket_oco_then_a_lagging_book_never_re_places_the_target_on_a_flat_account(self):
        from server.order_ws import apply_order_event
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        s = self.row(o).stop_order_id
        self.fy.fill(s, 95.0)
        self._lag(s, 2)
        apply_order_event(self.db, self.user, 'A', 'T', {'id': s, 'status': 2, 'qty': 10, 'filledQty': 10,
                                                          'tradedPrice': 95.0})
        for _ in range(5):
            self.tick_like()
            self.assertEqual([w for w in self.fy.working() if w['symbol'] == X], [])   # nothing to sell short with
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason, r.exit_price, r.pnl), ('closed', 'stop', 95.0, -50.0))

    def test_the_sibling_is_re_placed_after_60_s_when_the_book_still_shows_its_partner_working(self):
        from server.order_ws import apply_order_event
        clock = [1000.0]
        p = patch.object(oe, '_mono', lambda: clock[0]); p.start(); self.addCleanup(p.stop)
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        s, t = self.row(o).stop_order_id, self.row(o).target_order_id
        # a socket event that turned out wrong: the stop is still working at FYERS
        apply_order_event(self.db, self.user, 'A', 'T', {'id': s, 'status': 2, 'qty': 10, 'filledQty': 10})
        self.assertEqual(self.fy.orders[t]['status'], CANCELLED)
        self.tick_like()
        self.assertEqual([w['id'] for w in self.fy.working()], [s])      # held for now: no new target yet
        clock[0] += 61
        self.tick_like(); self.tick_like()
        r = self.row(o)
        self.assertEqual(r.status, 'open')
        self.assertEqual(len([w for w in self.fy.working() if w['orderTag'] == f'1:rr{o.id}t']), 1)   # target back

    def test_r3d_a_wrong_target_fill_event_puts_the_stop_back_as_soon_as_fyers_still_shows_the_holding(self):
        from server.order_ws import apply_order_event
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        s, t = self.row(o).stop_order_id, self.row(o).target_order_id
        apply_order_event(self.db, self.user, 'A', 'T', {'id': t, 'status': 2, 'qty': 10, 'filledQty': 10})
        self.assertEqual(self.fy.orders[s]['status'], CANCELLED)          # (the OCO cancel of the stop)
        self.tick_like()
        stops = [w for w in self.fy.working() if w['symbol'] == X and w['type'] in (3, 4)]
        self.assertEqual([x['qty'] for x in stops], [10])                 # FYERS still holds 10: the stop is back now

    def test_a_forced_exit_is_never_held_by_the_socket_hold(self):
        from server.order_ws import apply_order_event
        self.fy.auto_fill_market = True
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        s = self.row(o).stop_order_id
        apply_order_event(self.db, self.user, 'A', 'T', {'id': s, 'status': 2, 'qty': 10, 'filledQty': 10})   # wrong
        self.fy.cancel_lag_reads = 2                                      # cancels take a moment to show
        oe._exit_live(self.db, self.user, 'A', 'T', self.row(o), 'square_off'); self.db.commit()
        for _ in range(4):
            self.tick_like()
        self.assertEqual((self.row(o).status, self.fy.net(X)), ('closed', 0))      # well within the 60 s hold

    def test_the_urgent_flag_is_consumed_before_the_order_book_read(self):
        self.open_app_long(qty=10, entry=100.0, stop=95.0)
        real = bo.fetch_orderbook

        def read(app_id, token):
            out = real(app_id, token)
            oe._BOOK_URGENT.add(self.user.id)                  # an event lands while the book is being read
            return out
        with patch.object(bo, 'fetch_orderbook', side_effect=read):
            self.all_passes(1)
        self.assertIn(self.user.id, oe._BOOK_URGENT)           # still pending: the next pass syncs again


# ----------------------------------------------------------------------------------------------------------------
# L-A3: a failed cancel must not leave a detached working stop
# ----------------------------------------------------------------------------------------------------------------
class LA3_FailedCancelTest(AuditBase):
    def test_P9_stop_stays_attached_until_the_book_shows_it_cancelled(self):
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        sid = o.stop_order_id
        self.fy.manual_order(X, SELL, 10, type=4, stop=96.0, limit=95.5)        # the user's own stop for all 10
        self.fy.fail_cancels = 1
        self.all_passes(1)
        r = self.row(o)
        self.assertEqual((r.stop_order_id, self.fy.orders[sid]['status']), (sid, WORKING))   # not detached
        self.all_passes(6)
        r = self.row(o)
        sells = [(x['qty'], x['orderTag']) for x in self.fy.working() if x['side'] == SELL and x['symbol'] == X]
        self.assertEqual(sells, [(10, '2:Untagged')])          # one stop, theirs: 10 working against 10 held
        self.assertIsNone(r.stop_order_id)
        self.assertFalse([t for t in self.texts() if 'rejected or cancelled' in t])   # our own cancel: no alarm

    def test_target_stays_attached_until_the_book_shows_it_cancelled(self):
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        tid = o.target_order_id
        self.fy.manual_order(X, SELL, 10, type=1, limit=112.0)                  # the user's own target for all 10
        self.fy.fail_cancels = 1
        self.all_passes(1)
        self.assertEqual((self.row(o).target_order_id, self.fy.orders[tid]['status']), (tid, WORKING))
        self.all_passes(6)
        limits = [(x['qty'], x['orderTag']) for x in self.fy.working()
                  if x['side'] == SELL and x['symbol'] == X and x['type'] == 1]
        self.assertEqual(limits, [(10, '2:Untagged')])
        self.assertIsNone(self.row(o).target_order_id)


# ----------------------------------------------------------------------------------------------------------------
# L-A4: an empty positions reply never closes an adopted row
# ----------------------------------------------------------------------------------------------------------------
class LA4_EmptyPositionsTest(AuditBase):
    def _adopted_without_entry_id(self):
        oid = self.fy.manual_order(Y, BUY, 80, type=1, limit=200.0)             # part-filled: never status 'filled'
        self.fy.fill(oid, 200.0, qty=50)
        self.fy.ltp[Y] = 200.0
        self.all_passes(4); self.age_rows()
        [r] = self.fyers_rows('Y')
        self.assertIsNone(r.broker_order_id)
        return r

    def test_P10_empty_positions_reply_leaves_the_adopted_row_and_its_stop_alone(self):
        r = self._adopted_without_entry_id()
        sid = r.stop_order_id
        self.fy.empty_positions = True
        with patch.object(oe, '_one_book', return_value=False):      # two-way sync OFF: a plain app trade
            self.all_passes(3)
        self.fy.empty_positions = False
        r = self.row(r)
        self.assertEqual((r.status, r.stop_order_id, self.fy.net(Y)), ('open', sid, 50))
        self.assertEqual(self.fy.orders[sid]['status'], WORKING)

    def test_an_exit_of_an_adopted_row_is_still_sent_on_an_empty_positions_reply(self):
        self.fy.auto_fill_market = True
        r = self._adopted_without_entry_id()
        self.fy.orders[[k for k, v in self.fy.orders.items() if v['status'] == WORKING and v['side'] == BUY][0]][
            'status'] = CANCELLED                              # (the rest of the user's buy order is gone)
        self.fy.empty_positions = True
        oe._exit_live(self.db, self.user, 'A', 'T', r, 'manual'); self.db.commit()
        self.fy.empty_positions = False
        self.all_passes(3)
        r = self.row(r)
        self.assertEqual((r.status, self.fy.net(Y)), ('closed', 0))            # really sold - not "already flat"
        self.assertNotIn('already flat', r.note or '')

    def test_part_exit_fill_and_an_empty_positions_reply_do_not_close_the_adopted_row(self):
        r = self._adopted_without_entry_id()
        oe._exit_live(self.db, self.user, 'A', 'T', r, 'manual'); self.db.commit()
        r = self.row(r)
        x = self.fy.orders[r.exit_order_id]
        x['qty'] = 20; self.fy.fill(x['id'], 200.0)            # the exit filled for 20 only
        self.fy.empty_positions = True
        self.all_passes(1)
        self.fy.empty_positions = False
        r = self.row(r)
        self.assertEqual((r.status, r.booked_qty, self.fy.net(Y)), ('open', 20, 30))


# ----------------------------------------------------------------------------------------------------------------
# L-A5: a cancelled stop is re-placed, never a reason to sell a FYERS-placed position
# ----------------------------------------------------------------------------------------------------------------
class LA5_StopCancelledTest(AuditBase):
    def test_P6_user_cancelling_the_stop_of_a_fyers_placed_position_never_exits_it(self):
        self.fy.auto_fill_market = True
        self.fy.manual(Y, BUY, 50, 200.0)
        self.fy.ltp[Y] = 200.0
        self.all_passes(4); self.age_rows()
        [r] = self.fyers_rows('Y')
        for _ in range(4):
            r = self.row(r)
            self.fy.orders[r.stop_order_id]['status'] = CANCELLED               # cancelled by hand in the FYERS app
            self.all_passes(2)
        self.all_passes(3)
        r = self.row(r)
        self.assertEqual((r.status, self.fy.net(Y)), ('open', 50))
        self.assertEqual(self.fy.orders[r.stop_order_id]['status'], WORKING)    # re-placed every time
        self.assertFalse([t for t in self.texts() if 'Exiting the position' in t])

    def test_user_cancelling_the_stop_of_an_app_position_re_places_it_without_counting(self):
        self.fy.auto_fill_market = True
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        for _ in range(4):
            r = self.row(o)
            self.fy.orders[r.stop_order_id]['status'] = CANCELLED
            self.all_passes(2)
        r = self.row(o)
        self.assertEqual((r.status, self.fy.net(X)), ('open', 10))
        self.assertEqual(self.fy.orders[r.stop_order_id]['status'], WORKING)

    def _clock(self):
        clock = [1000.0]
        p = patch.object(oe, '_mono', lambda: clock[0]); p.start(); self.addCleanup(p.stop)
        return clock

    def _reject_round(self, o, passes=2):
        self.fy.reject_later(self.row(o).stop_order_id)
        self.all_passes(passes)                                # seen rejected + re-placed, then seen WORKING

    def test_stop_accepted_then_rejected_5_times_in_30_minutes_exits_an_app_position(self):
        self.fy.auto_fill_market = True
        clock = self._clock()
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        for i in range(oe._STOP_REJECTS_TO_EXIT - 1):
            self._reject_round(o); clock[0] += 60
            self.assertEqual(self.row(o).status, 'open', f'round {i}')
        self._reject_round(o)
        self.assertEqual(self.fy.net(X), 0)                    # the 5th within 30 min: out at market
        self.assertEqual(self.row(o).exit_reason, 'stop_fail')
        self.assertTrue([t for t in self.texts() if 'rejected 3 times' in t])    # re-alerted every 3

    def test_a_stop_working_5_minutes_resets_the_count(self):
        self.fy.auto_fill_market = True
        clock = self._clock()
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        for _ in range(3):
            self._reject_round(o); clock[0] += 30
        clock[0] += 5 * 60; self.all_passes(1)                 # its stop has worked for 5 minutes
        for _ in range(4):
            self._reject_round(o); clock[0] += 30
        self.assertEqual((self.row(o).status, self.fy.net(X)), ('open', 10))   # 3 + 4, never 5 in a row

    def test_rejections_spread_over_more_than_30_minutes_do_not_exit(self):
        self.fy.auto_fill_market = True
        clock = self._clock()
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        for _ in range(6):
            self._reject_round(o, passes=1); clock[0] += 10 * 60
        self.assertEqual((self.row(o).status, self.fy.net(X)), ('open', 10))

    def test_a_merged_position_is_not_market_exited_when_fyers_keeps_rejecting_its_stop(self):
        self.fy.auto_fill_market = True
        self._clock()
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        self.fy.manual(X, BUY, 10, 101.0)
        self.all_passes(4)
        self.assertEqual(self.row(o).fyers_merged, 1)
        for _ in range(oe._STOP_REJECTS_TO_EXIT + 2):
            self.fy.reject_later(self.row(o).stop_order_id)
            oe._sync_live(self.db, self.user, [self.row(o)]); self.db.commit()
        self.all_passes(2)
        self.assertEqual((self.row(o).status, self.fy.net(X)), ('open', 20))
        loud = [t for t in self.texts() if 'NOT being closed' in t]
        self.assertEqual(len(loud), 2)                         # at 3 and at 6 rejections

    def test_a_hand_cancelled_stop_is_restored_only_for_what_the_users_own_stops_do_not_cover(self):
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        sid = self.row(o).stop_order_id
        self.fy.orders[sid]['status'] = CANCELLED              # cancelled by hand in FYERS...
        self.fy.manual_order(X, SELL, 4, type=4, stop=96.0, limit=95.5)   # ...and the user's own stop for 4 placed
        with patch.object(oe, '_one_book', return_value=False):      # two-way sync OFF: a plain app trade
            self.all_passes(3)
        stops = [(x['qty'], x['orderTag']) for x in self.fy.working() if x['side'] == SELL and x['type'] in (3, 4)]
        self.assertEqual(sum(q for q, _ in stops), 10)         # working sell stops never exceed the 10 held
        self.assertEqual(sorted(stops), [(4, '2:Untagged'), (6, f'1:rr{o.id}s')])

    def test_a_hand_cancelled_stop_replaced_by_the_users_own_full_stop_is_not_doubled(self):
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        sid = self.row(o).stop_order_id
        self.fy.orders[sid]['status'] = CANCELLED
        self.fy.manual_order(X, SELL, 10, type=4, stop=96.0, limit=95.5)
        self.all_passes(3)
        stops = [(x['qty'], x['orderTag']) for x in self.fy.working() if x['side'] == SELL and x['type'] in (3, 4)]
        self.assertEqual(stops, [(10, '2:Untagged')])


# ----------------------------------------------------------------------------------------------------------------
# L-A6: FORCEMOT after an engine restart
# ----------------------------------------------------------------------------------------------------------------
class LA6_ForcemotAfterRestartTest(AuditBase):
    F = 'NSE:FORCEMOT-EQ'

    def _short_7_restart_then_stop_raised_to(self, leg_qty, added):
        self.fy.ltp[self.F] = 25215.0
        o = self.app_order(sym='FORCEMOT', side='SHORT', qty=7, entry=25215.0, stop=25490.0)
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 25215.0)
        self.sync()
        r = self.row(o); r.filled_at = datetime.utcnow() - timedelta(seconds=60); self.db.commit()
        stop_id = r.stop_order_id
        bo.OWN_LEG_QTY.clear(); oe._HELD_RAISE.clear()         # <- the engine pod restarts (a deploy)
        if added:
            self.fy.manual(self.F, SELL, added, 25420.0)
        self.fy.orders[stop_id]['qty'] = leg_qty
        oe._sync_live(self.db, self.user, [self.row(o)]); self.db.commit()
        self.fy.orders[stop_id]['qty'] = leg_qty               # (held at the user's size, as before the restart)
        self.fy.trigger_stop(stop_id); self.fy.fill(stop_id, 25490.0)
        oe._sync_live(self.db, self.user, [self.row(o)]); self.db.commit()
        self.all_passes(4)
        return self.row(o)

    def test_P7_added_shares_are_absorbed_at_the_close_after_a_restart(self):
        r = self._short_7_restart_then_stop_raised_to(14, added=7)
        self.assertEqual((r.status, r.qty, r.fyers_merged), ('closed', 14, 1))
        self.assertAlmostEqual(r.fill_price, 25317.5, places=6)
        self.assertEqual(r.pnl, -2415.0)                       # FYERS: 14 short avg 25,317.50 -> 25,490
        self.assertIn('includes 7 shares you added in FYERS', r.note)
        self.assertFalse([t for t in self.texts() if 'reverse position' in t.lower()])
        self.assertEqual(self.fyers_rows('FORCEMOT'), [])

    def test_an_overfill_nobody_can_explain_still_raises_the_alert_after_a_restart(self):
        r = self._short_7_restart_then_stop_raised_to(14, added=0)             # the leg bought 14 against 7 held
        self.assertIn('OVERFILL', r.note)
        self.assertTrue([t for t in self.texts() if 'reverse position' in t.lower()])


# ----------------------------------------------------------------------------------------------------------------
# L-A7: the exit price of a position closed outside the app
# ----------------------------------------------------------------------------------------------------------------
class LA7_FlatExitPriceTest(AuditBase):
    def test_P4_never_the_day_average_when_other_hand_trades_blend_into_it(self):
        self.fy.manual(X, BUY, 10, 90.0); self.fy.manual(X, SELL, 10, 95.0)     # a hand round trip on no row
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        self.fy.ltp[X] = 101.0
        self.fy.manual(X, SELL, 10, 101.0)                     # the app position closed by hand at 101
        self.all_passes(5)
        r = self.row(o)
        self.assertEqual((r.status, r.exit_price, r.pnl), ('closed', 101.0, 10.0))   # was 98 / -20 (FYERS day average)
        self.assertIn('approximate', r.note)                   # the last price, and it says so

    def test_priced_from_the_users_own_exit_fills_when_they_are_exactly_the_shares_closed(self):
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        reads = self.fy.tradebook_calls                        # (the entry fill's own true price)
        self.fy.manual(X, SELL, 4, 101.0); self.fy.manual(X, SELL, 6, 102.0)
        self.fy.ltp[X] = 107.0                                 # the price has moved on since
        self.all_passes(5)
        r = self.row(o)
        self.assertEqual(r.status, 'closed')
        self.assertAlmostEqual(r.exit_price, 101.6, places=6)
        self.assertAlmostEqual(r.pnl, 16.0, places=2)
        self.assertNotIn('approximate', r.note)
        self.assertEqual(self.fy.tradebook_calls, reads)       # no trade-book read for an exit price

    def _stop_fill_book_lags(self, reads, ltp=None):
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0)
        s = self.row(o).stop_order_id
        self.fy.fill(s, 95.0)
        if ltp:
            self.fy.ltp[X] = ltp
        LA2_SocketOcoLagTest._lag(self, s, reads)
        self.all_passes(4)
        return self.row(o)

    def test_15_a_stop_out_seen_flat_before_the_book_shows_the_fill_is_booked_at_the_fill(self):
        r = self._stop_fill_book_lags(2)
        self.assertEqual((r.status, r.exit_price, r.pnl), ('closed', 95.0, -50.0))
        self.assertNotIn('approximate', r.note or '')

    def test_15b_the_fresh_book_shows_the_fill(self):
        r = self._stop_fill_book_lags(1, ltp=93.0)
        self.assertEqual((r.status, r.exit_price, r.pnl), ('closed', 95.0, -50.0))
        self.assertNotIn('approximate', r.note or '')

    def _hand_sale_book_hides(self, reads):
        """App long 10; the user sells all 10 by hand at 101, and the order book does not list that sale for `reads`
        reads (positions already show the stock flat)."""
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        self.fy.ltp[X] = 101.0
        hid = self.fy.manual(X, SELL, 10, 101.0)
        real = self.fy.orderbook
        left = [reads]

        def ob():
            r = real()
            if left[0] > 0:
                left[0] -= 1
                r['orderBook'] = [v for v in r['orderBook'] if v['id'] != hid]
            return r
        self.fy.orderbook = ob
        return o

    def test_r4_legs_are_cancelled_at_once_when_fyers_shows_flat_and_the_close_waits_for_the_fills(self):
        clock = [1000.0]
        p = patch.object(oe, '_mono', lambda: clock[0]); p.start(); self.addCleanup(p.stop)
        o = self._hand_sale_book_hides(4)
        self.all_passes(1)
        self.assertEqual([w for w in self.fy.working() if w['symbol'] == X], [])   # never a stop on a flat account
        self.assertEqual(self.row(o).status, 'open')                              # its close waits for the fills
        self.assertIn(self.user.id, oe._BOOK_URGENT)                               # ...synced every pass
        self.all_passes(1); clock[0] += 5
        self.assertEqual([w for w in self.fy.working() if w['symbol'] == X], [])   # nothing re-placed meanwhile
        self.all_passes(2)
        r = self.row(o)
        self.assertEqual((r.status, r.exit_price, r.pnl), ('closed', 101.0, 10.0))  # the hand sale, exactly
        self.assertNotIn('approximate', r.note or '')

    def _restart(self):
        for d in (oe._FLAT_WAITS, oe._OWN_CANCELS, oe._BOOK_URGENT, oe._STOP_LEG_REJECTS, oe._ALERTED):
            d.clear()

    def _no_leg_ever_working(self, o, passes, restart_at):
        for i in range(passes):
            if i == restart_at:
                self._restart()
            self.all_passes(1)
            self.assertEqual([w for w in self.fy.working() if w['symbol'] == X], [], f'pass {i}')
        self.assertFalse([t for t in self.texts() if 'cancelled at the broker' in t])
        return self.row(o)

    def test_r5b_a_restart_mid_wait_never_re_places_the_legs_of_a_stopped_out_row(self):
        o = self.open_app_long(qty=10, entry=100.0, stop=95.0, target=110.0)
        s = self.row(o).stop_order_id
        self.fy.ltp[X] = 93.0
        self.fy.fill(s, 95.0)
        LA2_SocketOcoLagTest._lag(self, s, 6)
        r = self._no_leg_ever_working(o, 6, restart_at=1)
        self.assertEqual((r.status, r.exit_price, r.pnl), ('closed', 95.0, -50.0))

    def test_r5d_a_restart_mid_wait_never_re_places_the_legs_of_a_hand_sold_row(self):
        o = self._hand_sale_book_hides(4)
        r = self._no_leg_ever_working(o, 6, restart_at=1)
        self.assertEqual((r.status, r.exit_price, r.pnl), ('closed', 101.0, 10.0))

    def test_the_wait_is_capped_at_15_seconds_then_the_last_price_is_used_and_said(self):
        clock = [1000.0]
        p = patch.object(oe, '_mono', lambda: clock[0]); p.start(); self.addCleanup(p.stop)
        o = self._hand_sale_book_hides(50)
        self.fy.ltp[X] = 102.0
        self.all_passes(2)
        self.assertEqual(self.row(o).status, 'open')
        clock[0] += 16
        self.all_passes(1)
        r = self.row(o)
        self.assertEqual((r.status, r.exit_price), ('closed', 102.0))
        self.assertIn('approximate', r.note)
        self.assertEqual([w for w in self.fy.working() if w['symbol'] == X], [])

    def test_second_hand_close_in_the_stock_is_priced_from_its_own_fills(self):
        self.fy.ltp[Y] = 200.0
        self.fy.manual(Y, BUY, 50, 200.0)
        self.all_passes(3); self.age_rows()
        self.fy.manual(Y, SELL, 50, 204.0)
        self.all_passes(4); self.age_closed()
        self.fy.manual(Y, BUY, 50, 210.0)
        self.all_passes(4); self.age_rows()
        self.fy.manual(Y, SELL, 50, 207.0)
        self.fy.ltp[Y] = 220.0
        self.all_passes(4)
        rows = sorted(self.fyers_rows('Y'), key=lambda r: r.id)
        self.assertEqual([(r.status, r.fill_price, r.exit_price, r.pnl) for r in rows],
                         [('closed', 200.0, 204.0, 200.0), ('closed', 210.0, 207.0, -150.0)])


# ----------------------------------------------------------------------------------------------------------------
# L-A8: cover / bracket order positions are not adopted
# ----------------------------------------------------------------------------------------------------------------
class LA8_CoverOrderTest(AuditBase):
    def test_C1_a_cover_order_position_is_left_to_fyers_and_the_user_is_told_once(self):
        self.fy.auto_fill_market = True
        self.fy.ltp[Y] = 200.0
        self.fy.manual(Y, BUY, 50, 200.0, product='CO')
        self.all_passes(6)
        self.assertEqual(self.fyers_rows('Y'), [])
        self.assertEqual([o for o in self.fy.orders.values() if o['orderTag'].startswith('1:rr')], [])   # nothing sent
        told = [t for t in self.texts() if 'cover' in t.lower()]
        self.assertEqual(len(told), 1)

    def test_a_cover_order_round_trip_then_an_intraday_hand_buy_is_adopted_with_a_stop(self):
        self.fy.ltp[Y] = 100.0
        self.fy.manual(Y, BUY, 10, 100.0, product='CO'); self.fy.manual(Y, SELL, 10, 101.0, product='CO')
        self.all_passes(2)
        self.fy.manual(Y, BUY, 50, 102.0)
        self.fy.ltp[Y] = 102.0
        self.all_passes(4); self.age_rows(); self.all_passes(2)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.status, r.qty, r.fill_price), ('open', 50, 102.0))
        self.assertNotIn('APPROXIMATE', r.note or '')
        self.assertTrue(r.stop_order_id)
        self.assertFalse([t for t in self.texts() if 'cover/bracket' in t])     # no CO position open: no alert

    def test_an_open_cover_order_is_left_alone_and_the_intraday_part_is_adopted(self):
        self.fy.ltp[Y] = 100.0
        self.fy.manual(Y, BUY, 10, 100.0, product='CO')
        self.fy.manual(Y, BUY, 30, 100.0)
        self.all_passes(4); self.age_rows(); self.all_passes(2)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.status, r.qty), ('open', 30))
        self.assertEqual(self.fy.orders[r.stop_order_id]['qty'], 30)
        self.assertEqual(len([t for t in self.texts() if 'cover/bracket' in t]), 1)

    def test_an_intraday_position_is_still_adopted(self):
        self.fy.ltp[Y] = 200.0
        self.fy.manual(Y, BUY, 50, 200.0)
        self.all_passes(3)
        self.assertEqual(len(self.fyers_rows('Y')), 1)


# ----------------------------------------------------------------------------------------------------------------
# Review: an unconfirmed semi ticket expires at the square-off time (default 15:00, never after 15:19)
# ----------------------------------------------------------------------------------------------------------------
class ExpireAwaitingTest(AuditBase):
    def _ticket_at(self, hhmm, user_cutoff=None):
        from radar.utils import IST
        from server.models import Settings
        if user_cutoff:
            self.db.add(Settings(user_id=self.user.id, data={'square_off_time': user_cutoff})); self.db.commit()
        o = Order(user_id=self.user.id, symbol='X', side='LONG', qty=1, entry=100.0, stop=95.0, status='awaiting',
                  mode='live', source='manual', order_type='market', created_at=datetime.utcnow())
        self.db.add(o); self.db.commit()
        h, m = map(int, hhmm.split(':'))
        now = datetime.now(IST).replace(hour=h, minute=m)
        o.created_at = now.astimezone(__import__('datetime').timezone.utc).replace(tzinfo=None); self.db.commit()
        with patch('radar.utils.now_ist', return_value=now), patch('radar.utils.load_config', return_value={}):
            oe._expire_awaiting(self.db)
        return self.row(o).status

    def test_the_default_is_15_00(self):
        self.assertEqual(self._ticket_at('15:05'), 'cancelled')

    def test_before_the_default_it_stays(self):
        self.assertEqual(self._ticket_at('14:55'), 'awaiting')

    def test_a_later_user_time_is_clamped_to_15_19(self):
        self.assertEqual(self._ticket_at('15:20', user_cutoff='15:25'), 'cancelled')


# ----------------------------------------------------------------------------------------------------------------
# L-C
# ----------------------------------------------------------------------------------------------------------------
class LC_OthersTest(AuditBase):
    def test_C2_a_closed_adopted_row_without_an_entry_id_is_swept(self):
        oid = self.fy.manual_order(Y, BUY, 80, type=1, limit=200.0)
        self.fy.fill(oid, 200.0, qty=50)
        tgt = self.fy.manual_order(Y, SELL, 50, type=1, limit=215.0)
        self.fy.ltp[Y] = 200.0
        self.all_passes(4); self.age_rows()
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.broker_order_id, r.target_order_id), (None, tgt))
        sid = r.stop_order_id
        self.fy.trigger_stop(sid); self.fy.fill(sid, 198.0)
        self.fy.fail_cancels = 1                               # the OCO cancel of the target fails once
        oe._sync_live(self.db, self.user, [self.row(r)]); self.db.commit()
        r = self.row(r)
        self.assertEqual((r.status, self.fy.orders[tgt]['status']), ('closed', WORKING))
        swept = oe._closed_rows_to_sweep(self.db)              # what tick() hands to the sweep
        self.assertIn(r.id, [x.id for x in swept])
        oe._sync_live(self.db, self.user, swept); self.db.commit()
        self.assertEqual(self.fy.orders[tgt]['status'], CANCELLED)

    def test_one_bad_row_does_not_stop_the_users_other_rows(self):
        a = self.open_app_long(sym='X', qty=10, entry=100.0, stop=95.0)
        b = self.app_order(sym='Y', qty=5, entry=100.0, stop=95.0)
        self.fy.fill(self.fy.by_tag(f'rr{b.id}')[0]['id'], 100.0)
        real = oe._sync_open

        def flaky(db, user, app_id, token, o, book, get_net):
            if o.id == a.id:
                o.note = 'half-applied change'
                raise RuntimeError('boom')
            return real(db, user, app_id, token, o, book, get_net)
        with patch.object(oe, '_sync_open', side_effect=flaky):
            oe._sync_live(self.db, self.user, [self.row(a), self.row(b)]); self.db.commit()
            oe._sync_live(self.db, self.user, [self.row(a), self.row(b)]); self.db.commit()
        rb = self.row(b)
        self.assertEqual(rb.status, 'open')
        self.assertTrue(rb.stop_order_id)                      # the second row got its stop
        self.assertNotIn('half-applied', self.row(a).note or '')    # the failed row's half change was rolled back

    def test_tick_rolls_back_a_users_failed_live_pass(self):
        a = self.open_app_long(sym='X', qty=10, entry=100.0, stop=95.0)

        def boom(db, user, orders):
            orders[0].note = 'half-applied change'
            raise RuntimeError('boom')
        with patch.object(oe, '_auto_trade', return_value=0), patch.object(oe, '_auto_trade_smc', return_value=0), \
                patch.object(oe, '_expire_awaiting', return_value=0), patch.object(oe, '_loss_guard', return_value=0), \
                patch.object(oe, '_book_only_passes'), patch.object(oe, '_square_off_paper', return_value=0), \
                patch.object(oe, '_square_off_live', return_value=0), patch.object(oe, '_square_off_sim', return_value=0), \
                patch('server.capital.refresh_all'), patch.object(oe, '_sync_live', side_effect=boom):
            oe.tick(self.db)
            self.db.commit()                                   # (a later commit in the same session)
        self.assertNotIn('half-applied', self.row(a).note or '')


if __name__ == '__main__':
    import unittest
    unittest.main()
