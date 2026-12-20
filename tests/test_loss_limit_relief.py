"""The daily loss limit in LIVE trading: the rule is HEAD's - the day figure is the WORSE of the app rows' figure and
FYERS's own account figure - plus ONE narrow relief built only from hard fill data (order_engine._tradebook_relief):
when the breach comes from the app's rows alone and FYERS's figure does not breach, the figure is worked out again
from today's trade book for the stocks the user traded by hand, and the block lifts only if BOTH that figure and
FYERS's own are above the limit. Anything unknown, failed or inconsistent: no relief, exactly the old rule.

Capital 100,000, limit 3% = -3,000 throughout."""
import math
import random
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server import broker_orders as bo
from server import order_engine as oe
from server.models import Base, Order, User
from tests.test_manual_trades import BUY, SELL, X, Y, ManualTradesTest

CFG = {'daily_max_loss_pct': 3.0}
CAP = 100000.0
LIMIT = -3000.0

# The GOLDEN REFERENCE: `_day_pnl` exactly as it was before the relief existed - a frozen, verbatim copy of
# server/order_engine.py at commit 3c2a443. The rule the relief must never be weaker than. Do not edit it.
GOLDEN_DAY_PNL_SRC = r'''
def _day_pnl(db: Session, user: User, pm: dict) -> float:
    """Today's net P&L for the kill switch: realised on trades closed today plus mark-to-market on what is
    still open. Only the book the user is actually trading counts: live rows for a live user, paper rows
    otherwise, and never practice-simulation rows. (A sim loss must not flatten real positions, and a
    paper profit must not hide a real loss.)"""
    from radar.utils import now_ist
    today = now_ist().date()
    mode = 'live' if (getattr(user, 'trading_mode', 'paper') == 'live' and not user.sim_enabled) else 'paper'
    total = 0.0
    for o in db.query(Order).filter(Order.user_id == user.id, Order.sim == 0, Order.mode == mode,
                                    Order.status.in_(('closed', 'open'))).all():
        if o.status == 'closed':
            if _ist_date(o.closed_at) == today:
                total += (o.pnl or 0.0)
        else:
            px = pm.get(watchpins.bare(o.symbol))
            ref = o.fill_price if o.fill_price is not None else o.entry
            total += (o.booked_pnl or 0.0)
            if px and ref:
                total += (px - ref) * _remaining(o) * (1 if o.side == 'LONG' else -1)
    if mode == 'live':
        # Owner's rule (2026-12-16): the daily loss limit covers the WHOLE FYERS intraday account, manual trades
        # included. Never less protective than the app's own figure: the worse of the two counts.
        acct = _broker_day_pnl(db, user)
        if acct is not None:
            total = min(total, acct)
    return total
'''
_golden_ns = dict(oe.__dict__)                # (its helpers - _broker_day_pnl, _remaining, ... - are the engine's own)
exec(compile(GOLDEN_DAY_PNL_SRC, 'golden_day_pnl_3c2a443', 'exec'), _golden_ns)
golden_day_pnl = _golden_ns['_day_pnl']


def same_float(a, b):
    """Bit-identical (NaN equal to NaN)."""
    return a == b or (isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b))


class ReliefTest(ManualTradesTest):
    def setUp(self):
        super().setUp()
        for d in (oe._RELIEF_BOOK, oe._RELIEF_EXTRA, oe._RELIEF_LAST, oe._RELIEF_PRICE_AT):
            d.clear()
        self.fy.report_pnl = True
        self.hours = patch.object(oe, '_book_hours', return_value=True)
        self.hours.start()
        self.book_reads = 0
        self.fail_book = False
        real = self.fy.tradebook

        def tradebook():
            self.book_reads += 1
            if self.fail_book:
                raise ConnectionError('timeout')
            return real()
        self.fy.tradebook = tradebook

    def tearDown(self):
        self.hours.stop()
        for d in (oe._RELIEF_BOOK, oe._RELIEF_EXTRA, oe._RELIEF_LAST, oe._RELIEF_PRICE_AT):
            d.clear()
        super().tearDown()

    def gate(self, pm=None):
        bo._PNL_CACHE.clear()
        blocked, _why, flatten = oe._account_gate(self.db, self.user, {}, CFG, CAP, pm or {})
        return blocked, flatten

    def figure(self, pm=None):
        bo._PNL_CACHE.clear()
        return oe._day_pnl(self.db, self.user, pm or {}, LIMIT)

    def app_stop_out(self, qty=200, at=80.0):
        """An app trade in X stopped out: 200 x (80 - 100) = -4,000."""
        o = self.open_app_long(qty=qty)
        o.exit_order_id, o.exit_sent_at, o.exit_reason = oe._EXIT_WANTED, datetime.utcnow(), 'stop'
        self.db.commit(); self.sync()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}x1')[0]['id'], at); self.sync(); self.sync()
        self.assertEqual((self.row(o).status, self.row(o).pnl), ('closed', -4000.0))
        self.book_reads = 0
        oe._RELIEF_BOOK.clear()
        return o

    # ---- the rule is HEAD's ------------------------------------------------------------------------------------
    def test_an_app_loss_with_no_hand_fill_is_blocked_whatever_fyers_reports(self):
        self.app_stop_out()
        self.assertEqual(self.gate(), (True, True))
        self.fy.report_pnl = False                               # FYERS answers ok with realised 0 (bad numbers)
        self.assertEqual(self.figure(), -4000.0)
        self.assertEqual(self.gate(), (True, True))

    def test_one_hand_share_in_the_stock_cannot_lift_a_real_block(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 1, 80.0); self.fy.manual(X, SELL, 1, 80.0)       # hand-touched, but it recovered nothing
        self.fy.report_pnl = False                               # ... and FYERS's P&L numbers read 0
        self.assertEqual(self.figure(), -4000.0)                 # the figure comes from the FILLS: still -4,000
        self.assertEqual(self.gate(), (True, True))

    def test_a_hand_loss_is_caught_by_fyers_figure_exactly_as_before_and_costs_no_trade_book_read(self):
        self.fy.manual(Y, BUY, 100, 100.0)
        self.fy.ltp[Y] = 50.0                                    # -5,000 by hand, no app trade at all
        self.assertEqual(self.figure(), -5000.0)
        self.assertEqual(self.gate(), (True, True))
        self.assertEqual(self.book_reads, 0)

    def test_no_trade_book_read_while_the_rows_figure_does_not_breach(self):
        self.open_app_long(qty=10)
        self.fy.manual(Y, BUY, 10, 100.0)
        self.book_reads = 0                                      # (the engine priced its own fill from the trade book)
        for _ in range(5):
            self.assertEqual(self.gate({'X': 99.0}), (False, False))
        self.assertEqual(self.book_reads, 0)

    def test_without_the_limit_the_figure_is_the_old_rule(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        bo._PNL_CACHE.clear()
        self.assertEqual(oe._day_pnl(self.db, self.user, {}), -4000.0)          # min(rows -4,000, account -500)
        self.assertEqual(self.book_reads, 0)

    # ---- the relief ----------------------------------------------------------------------------------------------
    def test_a_loss_recovered_by_hand_in_the_same_stock_lifts_the_block(self):
        # The owner's case 2026-12-17: the app's rows say -4,000; hand trades in the same stock recovered +3,500.
        for one_book in (True, False):
            with self.subTest(two_way_sync=one_book), patch.object(oe, '_one_book', return_value=one_book):
                self.tearDown(); self.setUp()
                self.app_stop_out()
                self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
                self.assertAlmostEqual(self.figure(), -500.0, places=2)
                for _ in range(5):
                    self.assertEqual(self.gate(), (False, False))
                self.assertEqual(self.book_reads, 1)             # one read, kept ~30 s

    def test_a_loss_recovered_by_hand_in_another_stock_lifts_the_block(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 100, 135.0)
        self.assertAlmostEqual(self.figure(), -500.0, places=2)
        self.assertEqual(self.gate(), (False, False))

    def test_a_hand_position_still_held_is_marked_at_the_feed_price_else_fyers_last_price(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 50, 170.0)   # +3,500 realised, 50 Y still held
        self.fy.ltp[Y] = 100.0
        self.assertAlmostEqual(self.figure({'Y': 98.0}), -4000.0 + 3500.0 - 100.0, places=2)   # the app's feed price
        oe._RELIEF_BOOK.clear()
        self.assertAlmostEqual(self.figure(), -500.0, places=2)                  # no feed price: FYERS's ltp (100)

    def test_the_block_needs_both_figures_above_the_limit(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 100, 135.0)  # fills say -500 ...
        real = self.fy.positions

        def positions():
            r = real()
            for p in r['netPositions']:
                if 'Y' in p['symbol']:
                    p['realized_profit'] = 100.0                 # ... FYERS says Y made only 100: account -3,900
            return r
        self.fy.positions = positions
        self.assertEqual(self.gate(), (True, True))
        self.assertEqual(self.book_reads, 0)                     # FYERS's own figure breaches: nothing to work out

    # ---- a new fill must not flip the limit back on while one cached read lags the other (review r6, item 1) -----------
    def count_positions(self):
        self.pos_reads = 0
        real = self.fy.positions

        def positions():
            self.pos_reads += 1
            return real()
        self.fy.positions = positions

    def age_book(self, sec):
        t, f = oe._RELIEF_BOOK[self.user.id]
        oe._RELIEF_BOOK[self.user.id] = (t - sec, f)

    def age_positions(self, sec):
        for k, (m, snap) in list(bo._PNL_CACHE.items()):
            bo._PNL_CACHE[k] = (m - sec, {**snap, 'ts': snap['ts'] - sec})

    def held_gate(self, pm=None):
        """The gate WITHOUT dropping the positions snapshot first (it stays cached, as in production)."""
        blocked, _why, flatten = oe._account_gate(self.db, self.user, {}, CFG, CAP, pm or {})
        return blocked, flatten

    def test_flicker_A_the_app_re_enters_the_hand_touched_stock(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)   # true account P&L -500
        self.assertEqual(self.gate(), (False, False))
        o = self.open_app_long(qty=10)                           # a new app fill, a moment later: the kept book is behind
        self.book_reads = 0
        self.assertEqual(self.held_gate({'X': 100.0}), (False, False))           # settled on fresh reads, not HEAD's figure
        with patch.object(oe, '_price_map', return_value={'X': 100.0}), patch.object(oe, '_trading_capital', return_value=CAP), \
                patch.object(oe, 'user_settings', return_value={}), patch('server.notifications.notify_trade_alert'):
            self.assertEqual(oe._loss_guard(self.db, CFG), 0)    # nothing flattened
        self.assertEqual(self.fy.by_tag(f'rr{o.id}x1'), [])      # the position just opened is NOT being closed
        self.assertLessEqual(self.book_reads, 1)

    def test_flicker_B_a_new_hand_fill_seen_by_the_positions_but_not_by_the_cached_book(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 100, 135.0)
        self.assertEqual(self.gate(), (False, False))
        self.fy.manual(Y, BUY, 10, 135.0); self.fy.ltp[Y] = 135.0                # a small new hand position, P&L 0
        self.book_reads = 0
        self.assertEqual(self.gate({'Y': 135.0}), (False, False))                # positions new, book kept: re-read at once
        self.assertEqual(self.book_reads, 1)

    def test_flicker_C_a_new_hand_fill_seen_by_the_book_but_not_by_the_cached_positions(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 100, 135.0)
        self.assertEqual(self.gate(), (False, False))
        self.fy.manual(Y, BUY, 10, 135.0); self.fy.ltp[Y] = 135.0
        self.age_book(32); self.age_positions(10)                # the book is re-read on schedule; positions still cached
        self.count_positions()
        self.assertEqual(self.held_gate({'Y': 135.0}), (False, False))
        self.assertEqual(self.pos_reads, 1)                      # one fresh positions read settled it

    def test_a_guard_that_still_fails_on_fresh_reads_means_the_old_rule(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 100, 135.0)
        self.assertEqual(self.gate(), (False, False))
        self.fy.manual(Y, BUY, 10, 135.0)
        self.fy.trades = self.fy.trades[:-1]                     # FYERS's trade book really lacks that fill
        self.book_reads = 0
        self.assertEqual(self.gate({'Y': 135.0}), (True, True))
        self.assertEqual(self.book_reads, 1)

    def test_extra_reads_to_settle_a_guard_are_capped_at_four_a_minute(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 100, 135.0)
        self.assertEqual(self.gate(), (False, False))
        self.fy.manual(Y, BUY, 10, 135.0)
        self.fy.trades = self.fy.trades[:-1]                     # a disagreement that never settles
        bo._PNL_CACHE.clear()                                    # (the positions have the new fill; the trade book never will)
        self.count_positions(); self.book_reads = 0
        for _ in range(12):                                      # 12 passes within the same minute
            self.age_book(5); self.age_positions(5)
            self.assertEqual(self.held_gate({'Y': 135.0}), (True, True))
        # 60 simulated seconds: the 4 extra reads, plus the routine ones any minute has (the first positions read, one
        # positions refresh at its 45 s, one trade-book refresh at its 31 s)
        self.assertLessEqual(self.book_reads + self.pos_reads, oe._RELIEF_EXTRA_PER_MINUTE + 3)
        self.assertEqual(len(oe._RELIEF_EXTRA[self.user.id]), oe._RELIEF_EXTRA_PER_MINUTE)

    # ---- after market hours nothing is read and the day's last verdict stands ---------------------------------------------
    def test_after_hours_the_last_relief_of_the_day_stands_and_nothing_is_read(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        self.assertEqual(self.gate(), (False, False))
        self.book_reads = 0
        with patch.object(oe, '_book_hours', return_value=False):                # 15:31
            self.age_book(600)
            self.assertEqual(self.gate(), (False, False))        # not "daily loss limit hit" just because reads stopped
            self.assertEqual(self.book_reads, 0)
            day, fig = oe._RELIEF_LAST[self.user.id]
            oe._RELIEF_LAST[self.user.id] = ('2000-01-01', fig)                  # yesterday's verdict is never used
            self.assertEqual(self.gate(), (True, True))

    def test_after_hours_with_no_relief_worked_out_today_the_old_rule_holds(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        with patch.object(oe, '_book_hours', return_value=False):
            self.assertEqual(self.gate(), (True, True))
        self.assertEqual(self.book_reads, 0)

    def test_a_failed_relief_in_hours_clears_the_verdict_kept_for_after_hours(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        self.assertEqual(self.gate(), (False, False))
        self.fail_book = True; self.age_book(40)
        self.assertEqual(self.gate(), (True, True))
        with patch.object(oe, '_book_hours', return_value=False):
            self.assertEqual(self.gate(), (True, True))

    # ---- FYERS's last price is used only from a read of the last few seconds (review r6, item 3) ------------------------
    def test_a_held_hand_stock_off_the_feed_is_priced_from_a_fresh_positions_read_not_a_cached_one(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 400, 100.0); self.fy.manual(Y, SELL, 100, 135.0)  # +3,500 booked, 300 Y held
        self.fy.ltp[Y] = 100.0
        self.assertEqual(self.gate(), (False, False))            # true -500
        self.fy.ltp[Y] = 90.0                                    # Y falls 10: true -3,500, beyond the limit
        self.age_positions(oe._RELIEF_LTP_SECONDS + 5); self.count_positions()
        self.assertEqual(self.held_gate(), (True, True))         # the cached ltp (100) is NOT used: re-read, then blocked
        self.assertGreaterEqual(self.pos_reads, 1)

    def test_a_hand_position_held_off_the_feed_keeps_its_relief_all_minute_within_the_read_cap(self):
        # Steady state, not a transient: every pass needs FYERS's last price. The relief must hold for the whole minute
        # (dropping it would block AND flatten) and the price re-reads must stay inside the extra-read cap.
        self.app_stop_out()
        self.fy.manual(Y, BUY, 400, 100.0); self.fy.manual(Y, SELL, 100, 135.0)  # +3,500 booked, 300 Y held, Y off the feed
        self.fy.ltp[Y] = 100.0
        self.assertEqual(self.gate(), (False, False))
        import time as _t
        for _ in range(24):                                      # two simulated minutes, a pass every 5 s
            self.age_book(5); self.age_positions(5)
            now = _t.monotonic()
            oe._RELIEF_EXTRA[self.user.id] = [t - 5 for t in oe._RELIEF_EXTRA.get(self.user.id, [])]
            self.assertEqual(self.held_gate(), (False, False))
            recent = [t for t in oe._RELIEF_EXTRA.get(self.user.id, []) if now - t < 60.0]
            self.assertLess(len(recent), oe._RELIEF_EXTRA_PER_MINUTE)            # never exhausted: one is always spare

    def test_no_relief_from_an_old_last_price_when_no_extra_read_is_left(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 400, 100.0); self.fy.manual(Y, SELL, 100, 135.0)
        self.fy.ltp[Y] = 100.0
        self.assertEqual(self.gate(), (False, False))
        import time as _t
        oe._RELIEF_EXTRA[self.user.id] = [_t.monotonic()] * oe._RELIEF_EXTRA_PER_MINUTE   # the minute's extras are used
        oe._RELIEF_PRICE_AT[self.user.id] = _t.monotonic()                                # ... and so is the price refresh
        self.age_positions(oe._RELIEF_LTP_SECONDS + 5)
        self.assertEqual(self.held_gate(), (True, True))         # (price unchanged, but an old one is not trusted)

    # ---- one test per guard (each fails if its guard is removed: see the mutation check) --------------------------------
    def test_guard_no_relief_when_the_trade_book_lacks_the_apps_own_entry_fill(self):
        o = self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        entry_id = self.fy.by_tag(f'rr{o.id}')[0]['id']
        self.fy.trades = [t for t in self.fy.trades if t['orderNumber'] != entry_id]
        # without the entry BUY the book's net is -200: make the positions agree, so ONLY the entry guard can refuse
        real = self.fy.positions

        def positions():
            r = real()
            for p in r['netPositions']:
                if 'X' in p['symbol']:
                    p['netQty'] = -200; p['ltp'] = 80.0
            return r
        self.fy.positions = positions
        self.assertEqual(self.gate({'X': 80.0}), (True, True))

    def positions_say(self, sym, net, ltp):
        """FYERS's positions agree with a (tampered) trade book on the net quantity, so only the guard under test can refuse."""
        real = self.fy.positions

        def positions():
            r = real()
            for p in r['netPositions']:
                if sym in p['symbol']:
                    p['netQty'] = net; p['ltp'] = ltp
            return r
        self.fy.positions = positions

    def test_guard_no_relief_when_the_trade_book_lacks_the_exit_a_closed_row_closed_on(self):
        o = self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        exit_id = self.fy.by_tag(f'rr{o.id}x1')[0]['id']
        self.fy.trades = [t for t in self.fy.trades if t['orderNumber'] != exit_id]
        self.positions_say('X', 200, 115.0)                      # without the exit SELL the book's net is +200
        # (marked at 115 the 200 "still held" would look like +3,000, +3,500 by hand = +6,500: the row knows better)
        self.assertEqual(self.gate({'X': 115.0}), (True, True))

    def test_guard_no_relief_when_the_trade_book_has_only_part_of_the_apps_entry(self):
        o = self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        entry_id = self.fy.by_tag(f'rr{o.id}')[0]['id']
        for t in self.fy.trades:
            if t['orderNumber'] == entry_id:
                t['tradedQty'] = 150                             # 150 of the 200 shares the row knows were bought
        self.positions_say('X', -50, 80.0)
        self.assertEqual(self.gate({'X': 80.0}), (True, True))

    def test_guard_a_hand_short_still_held_needs_a_price_above_zero(self):
        self.app_stop_out()
        self.fy.manual(Y, SELL, 100, 135.0)                      # a hand SHORT, still open
        self.fy.ltp[Y] = 0.0; self.fy.report_pnl = False         # no usable price anywhere
        self.assertIsNone(oe._tradebook_relief(self.db, self.user, {}, {'X': -4000.0}))
        self.assertEqual(self.gate(), (True, True))
        oe._RELIEF_BOOK.clear(); oe._RELIEF_EXTRA.clear(); oe._RELIEF_PRICE_AT.clear()
        # marked at 0 the short would look like +13,500: with a real price (100) it is +3,500
        self.assertAlmostEqual(oe._tradebook_relief(self.db, self.user, {'Y': 100.0}, {'X': -4000.0}), -500.0, places=2)

    def test_guard_only_intraday_equity_fills_count(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0, product='CNC'); self.fy.manual(X, SELL, 100, 115.0, product='CNC')   # +3,500 DELIVERY
        self.fy.manual('NSE:NIFTY26DECFUT', BUY, 75, 24000.0, product='MARGIN')
        self.fy.manual('NSE:NIFTY26DECFUT', SELL, 75, 24100.0, product='MARGIN')                               # +7,500 F&O
        self.assertIsNone(oe._tradebook_relief(self.db, self.user, {}, {'X': -4000.0}))
        self.assertEqual(self.gate(), (True, True))

    def test_guard_a_cover_order_fill_is_intraday(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0, product='CO'); self.fy.manual(Y, SELL, 100, 135.0, product='CO')
        self.assertEqual(self.gate(), (False, False))

    # ---- final review (r8) ---------------------------------------------------------------------------------------------------
    def test_guard_no_relief_when_the_trade_book_lacks_the_stop_leg_a_closed_row_closed_on(self):
        # N1: a row closed by its protective STOP LEG (no exit order): that leg's fill must be in the trade book
        o = self.open_app_long(qty=200)
        stop_id = self.row(o).stop_order_id
        self.fy.fill(stop_id, 80.0); self.sync(); self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason, r.pnl), ('closed', 'stop', -4000.0))
        self.assertEqual(r.stop_order_id, stop_id)
        self.assertFalse(r.exit_order_id)
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        for d in (oe._RELIEF_BOOK, oe._RELIEF_EXTRA, oe._RELIEF_LAST, oe._RELIEF_PRICE_AT):
            d.clear()
        self.assertEqual(self.gate(), (False, False))            # complete book: -500, relief
        self.fy.trades = [t for t in self.fy.trades if t['orderNumber'] != stop_id]
        self.positions_say('X', 200, 115.0)                      # (so only the leg guard can refuse)
        for d in (oe._RELIEF_BOOK, oe._RELIEF_EXTRA, oe._RELIEF_LAST, oe._RELIEF_PRICE_AT):
            d.clear()
        self.assertEqual(self.gate({'X': 115.0}), (True, True))

    def test_the_extra_read_window_is_sixty_seconds(self):
        # N4: the allowance is "per minute" - used up now, it is back once those reads are more than 60 s old
        import time as _t
        uid = self.user.id
        for _ in range(oe._RELIEF_EXTRA_PER_MINUTE):
            self.assertTrue(oe._relief_extra_read(uid))
        self.assertFalse(oe._relief_extra_read(uid))
        oe._RELIEF_EXTRA[uid] = [t - 59 for t in oe._RELIEF_EXTRA[uid]]
        self.assertFalse(oe._relief_extra_read(uid))             # 59 s on: still used up
        oe._RELIEF_EXTRA[uid] = [t - 2 for t in oe._RELIEF_EXTRA[uid]]
        self.assertTrue(oe._relief_extra_read(uid))              # 61 s on: available again
        self.assertEqual(len(oe._RELIEF_EXTRA[uid]), 1)

    def test_the_price_refresh_has_its_own_allowance_of_one_read_per_twenty_seconds(self):
        import time as _t
        uid = self.user.id
        self.assertTrue(oe._relief_price_read(uid))
        self.assertFalse(oe._relief_price_read(uid))
        oe._RELIEF_PRICE_AT[uid] -= oe._RELIEF_LTP_SECONDS + 1
        self.assertTrue(oe._relief_price_read(uid))
        self.assertEqual(oe._RELIEF_EXTRA.get(uid, []), [])      # none of it came out of the settle allowance

    def test_the_price_refresh_still_works_when_the_settle_allowance_is_used_up(self):
        # I1: hand fills arriving used up the minute's "settle a guard" reads; the held off-feed stock's price refresh
        # has its own allowance, so the relief does not drop (which would block AND flatten at a true P&L of -500)
        import time as _t
        self.app_stop_out()
        self.fy.manual(Y, BUY, 400, 100.0); self.fy.manual(Y, SELL, 100, 135.0)   # +3,500, 300 Y held off the feed
        self.fy.ltp[Y] = 100.0
        self.assertEqual(self.gate(), (False, False))
        oe._RELIEF_EXTRA[self.user.id] = [_t.monotonic()] * oe._RELIEF_EXTRA_PER_MINUTE
        self.age_positions(oe._RELIEF_LTP_SECONDS + 5); self.count_positions()
        self.assertEqual(self.held_gate(), (False, False))
        self.assertEqual(self.pos_reads, 1)
        self.assertEqual(len(oe._RELIEF_EXTRA[self.user.id]), oe._RELIEF_EXTRA_PER_MINUTE)   # none taken from it

    def test_a_relief_that_fails_drops_the_kept_verdict_itself(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        self.assertEqual(self.gate(), (False, False))
        self.assertIn(self.user.id, oe._RELIEF_LAST)
        self.fail_book = True; self.age_book(40)
        self.assertIsNone(oe._tradebook_relief(self.db, self.user, {}, {'X': -4000.0}))   # called directly
        self.assertNotIn(self.user.id, oe._RELIEF_LAST)

    def test_M1_a_breach_through_fyers_own_figure_drops_the_verdict_kept_for_after_hours(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)    # 14:00: true -500, relief
        self.assertEqual(self.gate(), (False, False))
        self.assertIn(self.user.id, oe._RELIEF_LAST)
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 100, 50.0)    # 15:20: -5,000 by hand: true -5,500
        self.assertEqual(self.gate(), (True, True))              # FYERS's own figure breaches: no relief is even tried
        self.assertNotIn(self.user.id, oe._RELIEF_LAST)          # ... and the 14:00 verdict is gone
        with patch.object(oe, '_book_hours', return_value=False):
            self.fy.empty_positions = True                       # that evening FYERS's positions list is emptied
            self.assertEqual(self.gate(), (True, True))          # the old relief does NOT come back

    def test_M2_a_breach_shown_by_the_positions_read_the_relief_made_counts_in_the_same_call(self):
        Z = 'NSE:Z-EQ'
        self.app_stop_out()
        self.fy.manual(Y, BUY, 400, 100.0); self.fy.manual(Y, SELL, 100, 135.0)   # +3,500, 300 Y held off the feed
        self.fy.ltp[Y] = 100.0
        self.assertEqual(self.gate(), (False, False))
        o = oe._place_auto_order(self.db, self.user, symbol='Z', side='LONG', qty=300, entry=100.0, stop=80.0,
                                 target=None, order_type='market', source='auto', margin_used=0.0, note='t', sdata={},
                                 cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit(); self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0); self.sync()
        self.assertEqual(self.gate(), (False, False))            # an app position in Z, no feed price: rows count 0 for it
        self.fy.ltp[Z] = 88.0                                    # Z falls: true account -4,100
        self.age_positions(25)                                   # the kept snapshot (25 s old) still says -500
        self.assertEqual(self.held_gate(), (True, True))         # the relief re-read the positions: its breach counts NOW

    def test_M3_the_reliefs_trade_book_read_is_not_a_protective_call(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        seen = []
        real = bo.fetch_tradebook_fills
        with patch.object(bo, 'fetch_tradebook_fills', side_effect=lambda *a, **k: seen.append(k) or real(*a, **k)):
            self.assertEqual(self.gate(), (False, False))
        self.assertEqual(seen, [{'protective': False}])
        for d in (oe._RELIEF_BOOK, oe._RELIEF_EXTRA, oe._RELIEF_LAST, oe._RELIEF_PRICE_AT):
            d.clear()
        self.book_reads = 0
        br = bo._breaker('A')
        with patch.object(br, 'before', side_effect=bo.BrokerUnavailable('circuit open')):
            self.assertEqual(self.gate(), (True, True))          # breaker open: fails fast, no relief, the old rule
        self.assertEqual(self.book_reads, 0)                     # ... without a call to the failing broker

    # ---- hardening ---------------------------------------------------------------------------------------------------------
    def test_any_error_inside_the_relief_means_no_relief(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        with patch.object(oe, '_relief_figure', side_effect=RuntimeError('bug')):
            self.assertIsNone(oe._tradebook_relief(self.db, self.user, {}, {}))
            self.assertEqual(self.gate(), (True, True))

    def test_a_fractional_quantity_is_never_rounded_into_a_fill(self):
        for qty in (10.5, '10.5', True, 'ten', None, float('inf')):
            with self.subTest(qty=qty):
                self.fy.tradebook = lambda q=qty: {'s': 'ok', 'tradeBook': [
                    {'orderNumber': '1', 'symbol': X, 'side': 1, 'tradedQty': q, 'tradePrice': 100.0,
                     'productType': 'INTRADAY', 'orderTag': '2:Untagged'}]}
                with self.assertRaises(bo.OrderError):
                    bo.fetch_tradebook_fills('A', 'T')
        self.fy.tradebook = lambda: {'s': 'ok', 'tradeBook': [
            {'orderNumber': '1', 'symbol': X, 'side': 1, 'tradedQty': 10.0, 'tradePrice': 100.0, 'productType': 'INTRADAY',
             'orderTag': '2:Untagged'}]}
        self.assertEqual(bo.fetch_tradebook_fills('A', 'T')[0]['qty'], 10)

    def test_the_figure_without_a_limit_is_bit_identical_to_the_old_rule(self):
        # review r6 item 2: (a + b) + c is not a + (b + c) in floating point; -3000.0 vs -2999.9999999999995 flips the gate
        t = datetime.utcnow() - timedelta(minutes=5)
        rng = random.Random(3)
        with patch.object(oe, '_broker_day_pnl', return_value=None):
            for _ in range(300):
                a = -rng.randint(100000, 290000) / 100.0
                qty = rng.choice((10, 50, 100, 200)); px = rng.randint(9000, 9990) / 100.0
                b = round(-3000.0 - a - (px - 100.0) * qty, 2)
                self.db.query(Order).delete()
                self.db.add(Order(user_id=self.user.id, symbol='NSE:AAA-EQ', side='LONG', qty=10, entry=100.0, fill_price=100.0,
                                  mode='live', sim=0, status='closed', closed_at=t, pnl=a, source='auto'))
                self.db.add(Order(user_id=self.user.id, symbol='NSE:BBB-EQ', side='LONG', qty=qty * 2, booked_qty=qty, booked_pnl=b,
                                  entry=100.0, fill_price=100.0, mode='live', sim=0, status='open', filled_at=t, source='auto'))
                self.db.commit()
                pm = {'BBB': px}
                old, new = golden_day_pnl(self.db, self.user, pm), oe._day_pnl(self.db, self.user, pm)
                self.assertTrue(old == new and str(old) == str(new), (old, new))
                self.assertTrue(same_float(oe._day_pnl(self.db, self.user, pm, LIMIT), old))   # no FYERS figure: no relief

    # ---- no relief when anything is unknown ------------------------------------------------------------------------
    def test_trade_book_unreadable_stays_blocked_and_is_asked_at_most_twice_a_minute(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        self.fail_book = True
        for _ in range(5):
            self.assertEqual(self.gate(), (True, True))
        self.assertEqual(self.book_reads, 1)
        t, fills = oe._RELIEF_BOOK[self.user.id]
        oe._RELIEF_BOOK[self.user.id] = (t - oe._RELIEF_SECONDS - 1, fills)
        self.fail_book = False
        self.assertEqual(self.gate(), (False, False))
        self.assertEqual(self.book_reads, 2)

    def test_no_relief_outside_market_hours(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        with patch.object(oe, '_book_hours', return_value=False):
            self.assertEqual(self.gate(), (True, True))
        self.assertEqual(self.book_reads, 0)

    def test_no_relief_when_the_trade_book_is_behind_the_apps_own_fills(self):
        o = self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        exit_id = self.fy.by_tag(f'rr{o.id}x1')[0]['id']
        self.fy.trades = [t for t in self.fy.trades if t['orderNumber'] != exit_id]   # the app's exit fill is missing
        self.assertEqual(self.gate(), (True, True))

    def test_no_relief_when_the_trade_book_and_fyers_positions_disagree_on_what_is_held(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 100, 135.0)
        self.fy.trades = self.fy.trades[:-1]                     # the hand SELL is not in the trade book yet
        self.assertEqual(self.gate({'Y': 135.0}), (True, True))

    def test_no_relief_when_a_held_hand_stock_has_no_price(self):
        self.app_stop_out()
        self.fy.manual(Y, BUY, 100, 100.0); self.fy.manual(Y, SELL, 50, 170.0)
        self.fy.ltp[Y] = 0.0                                     # FYERS's last price is 0 and the feed has none
        self.fy.report_pnl = False
        self.assertEqual(self.gate(), (True, True))

    def test_no_relief_from_a_fill_that_cannot_be_read(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 100, 80.0); self.fy.manual(X, SELL, 100, 115.0)
        for bad in ({'tradePrice': float('nan')}, {'tradedQty': 0}, {'side': 0}, {'orderTag': None, '_drop': 'orderTag'}):
            with self.subTest(bad=bad):
                oe._RELIEF_BOOK.clear()
                keep = dict(self.fy.trades[-1])
                self.fy.trades[-1] = {k: v for k, v in {**keep, **bad}.items() if k not in ('_drop', bad.get('_drop'))}
                self.assertEqual(self.gate(), (True, True))
                self.fy.trades[-1] = keep

    def test_delivery_and_fno_fills_never_make_a_stock_hand_touched(self):
        self.app_stop_out()
        self.fy.manual(X, BUY, 5, 80.0, product='CNC')           # a delivery buy by hand in X
        self.fy.manual('NSE:NIFTY26DECFUT', BUY, 75, 24000.0, product='MARGIN')
        self.assertEqual(self.gate(), (True, True))


class ReliefHoldsOverTimeTest(ReliefTest):
    """Time-simulated engine passes in the relief state (after the reviewer's pnl_r8/test_r8_sim.py): a fake clock
    advances between passes, a hand position is held (on or off the app's feed), and hand clips keep arriving. The
    true P&L is -500 throughout (limit -3,000): the gate must NEVER block or flatten, and the relief's reads must stay
    inside their allowances."""

    def setUp(self):
        super().setUp()
        self.off = 0.0
        real_mono, real_time = time.monotonic, time.time
        self._clock = [patch('time.monotonic', lambda: real_mono() + self.off), patch('time.time', lambda: real_time() + self.off)]
        for p in self._clock:
            p.start()
        self._gov = (bo._Governor.PER_SEC, bo._Governor.PER_MIN)
        bo._Governor.PER_SEC = bo._Governor.PER_MIN = 10 ** 6    # no pacing sleeps in a simulation

    def tearDown(self):
        bo._Governor.PER_SEC, bo._Governor.PER_MIN = self._gov
        for p in self._clock:
            p.stop()
        super().tearDown()

    def simulate(self, *, step, seconds, fill_every, on_feed, socket, clips=6):
        self.app_stop_out()                                      # X: -4,000 (app rows)
        self.fy.manual(Y, BUY, 400, 100.0); self.fy.manual(Y, SELL, 100, 135.0)   # +3,500 by hand, 300 Y still held
        self.fy.ltp[Y] = 100.0
        self.count_positions()
        bo._PNL_CACHE.clear()
        self.assertEqual(self.held_gate(), (False, False))
        self.book_reads = self.pos_reads = 0
        pm = {'Y': 100.0} if on_feed else {}
        t, done, wrong, next_fill = 0, 0, [], fill_every
        while t < seconds:
            t += step; self.off += step
            if fill_every and done < clips and t >= next_fill:
                self.fy.manual(Y, SELL, 10, 100.0); done += 1; next_fill += fill_every   # sold at cost: P&L unchanged
                if socket:
                    bo.funds_changed('A')                        # the order socket drops the positions snapshot
            if self.held_gate(pm) != (False, False):
                wrong.append(t)
        return wrong, self.book_reads, self.pos_reads

    def test_a_held_hand_position_with_hand_clips_arriving_never_blocks_or_flattens(self):
        for step in (5, 2):
            for on_feed in (False, True):
                for socket in (True, False):
                    for fill_every in (0, 30, 20, 15, 10, 5):
                        with self.subTest(step=step, on_feed=on_feed, socket=socket, fill_every=fill_every):
                            self.tearDown(); self.setUp()
                            wrong, book, pos = self.simulate(step=step, seconds=120, fill_every=fill_every,
                                                             on_feed=on_feed, socket=socket)
                            self.assertEqual(wrong, [])          # never "daily loss limit hit" at a true P&L of -500
                            # two minutes: <= 2 x (2 routine book + 3 price + 8 settle) relief reads, plus the
                            # positions reads any two minutes have (the ~45 s snapshot, the socket's drops)
                            self.assertLessEqual(book, 2 * (2 + oe._RELIEF_EXTRA_PER_MINUTE))
                            self.assertLessEqual(book + pos, 2 * (2 + 3 + oe._RELIEF_EXTRA_PER_MINUTE) + 4 + 6)


class NeverWeakerThanTheOldRuleTest(unittest.TestCase):
    """Property, over randomized accounts and faults, against the GOLDEN copy of the old `_day_pnl`:
      * without a limit the figure is BIT-IDENTICAL to the old rule's, always;
      * with the limit it differs from the old rule's - min(rows, FYERS) - ONLY as the relief: the trade book shows a
        hand fill, the fills-derived figure and FYERS's own are both above the limit, and the trade book is not behind;
      * whenever at most ONE of the two sources is faulty, a lifted block means the account's true P&L really is above
        the limit.
    Accounts: longs and shorts, entries filled in several pieces, closed / open / part-booked rows, rows adopted from
    FYERS, hand round trips and open hand positions, and fills that must not count (delivery, F&O); cover-order fills
    that must. The app's price feed is sometimes empty."""
    SYMS = ('AAA', 'BBB', 'CCC', 'DDD')
    INTRADAY = ('INTRADAY', 'CO', 'BO')

    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool,
                                    future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()

    def tearDown(self):
        self.db.close(); self.engine.dispose()

    def scenario(self, rng):
        """One random day: rows added to the DB; returns (the complete trade book, prices)."""
        self.db.query(Order).delete(); self.db.commit()
        fills, price, n = [], {}, [0]

        def order_id():
            n[0] += 1
            return f'o{n[0]}'

        def fill(oid, sym, side, qty, px, tag, product='INTRADAY', symbol=None):
            fills.append({'order_id': oid, 'symbol': symbol or f'NSE:{sym}-EQ', 'side': side, 'qty': qty, 'price': px,
                          'product': product, 'tag': tag})

        def pieces(oid, sym, side, qty, px, tag):                # one order filled in 1-3 pieces at nearby prices
            left, k = qty, rng.choice((1, 1, 2, 3))
            val = 0.0
            for i in range(k):
                q = left if i == k - 1 else max(1, left // (k - i) - rng.randint(0, 2))
                p = round(px + rng.choice((0.0, 0.05, -0.05)), 2)
                fill(oid, sym, side, q, p, tag); left -= q; val += q * p
                if left <= 0:
                    break
            return val / qty                                     # the average fill price
        # "5 minutes ago", but never across IST midnight: these are TODAY's trades, also when the suite runs at 00:02.
        utc = datetime.utcnow()
        ist = utc + timedelta(hours=5, minutes=30)
        now = max(utc - timedelta(minutes=5), utc - (ist - ist.replace(hour=0, minute=0, second=0, microsecond=0)))
        for i, sym in enumerate(self.SYMS):
            price[sym] = round(rng.uniform(80, 120), 2)
            oid = i + 1
            kind = rng.choice(('app', 'app', 'app', 'adopted', 'none'))
            if kind != 'none':
                side = rng.choice(('LONG', 'LONG', 'SHORT'))
                sgn = 1 if side == 'LONG' else -1
                qty = rng.choice((10, 50, 100, 200))
                eid = order_id()
                # an adopted row's entry was placed by hand in FYERS: untagged, and the row has no entry order id
                entry = pieces(eid, sym, sgn, qty, 100.0, 'SymDet' if kind == 'adopted' else f'rr{oid}')
                o = Order(id=oid, user_id=self.user.id, symbol=f'NSE:{sym}-EQ', side=side, qty=qty, entry=entry,
                          fill_price=entry, mode='live', sim=0, source='fyers' if kind == 'adopted' else 'auto',
                          broker_order_id=None if kind == 'adopted' else eid, filled_at=now)
                state = rng.choice(('closed', 'closed', 'open', 'part'))
                if state == 'closed':
                    xid, px = order_id(), round(rng.uniform(70, 125), 2)
                    ex = pieces(xid, sym, -sgn, qty, px, f'rr{oid}x1')
                    o.status, o.closed_at, o.exit_price = 'closed', now, ex
                    o.pnl = o.gross_pnl = (ex - entry) * qty * sgn
                    how = rng.choice(('stop', 'target', 'manual'))
                    o.exit_reason = how
                    if how == 'stop':
                        o.stop_order_id = xid
                    elif how == 'target':
                        o.target_order_id = xid
                    else:
                        o.exit_order_id = xid
                elif state == 'part':                            # half booked on a target leg that is still attached
                    tid, px, half = order_id(), round(rng.uniform(95, 125), 2), qty // 2
                    ex = pieces(tid, sym, -sgn, half, px, f'rr{oid}t')
                    o.status, o.target_order_id = 'open', tid
                    o.booked_qty, o.booked_pnl = half, (ex - entry) * half * sgn
                else:
                    o.status = 'open'
                self.db.add(o)
            for _ in range(rng.choice((0, 0, 1, 2))):            # hand trades in the stock (a long or a short round trip)
                sgn, qty = rng.choice((1, 1, -1)), rng.choice((10, 50, 100))
                prod = rng.choice(('INTRADAY', 'INTRADAY', 'CO'))
                fill(order_id(), sym, sgn, qty, round(rng.uniform(70, 110), 2), 'SymDet', prod)
                if rng.random() < 0.7:
                    fill(order_id(), sym, -sgn, qty if rng.random() < 0.7 else qty // 2, round(rng.uniform(80, 140), 2),
                         'SymDet', prod)
            if rng.random() < 0.25:                              # a DELIVERY trade by hand: never an intraday fill
                fill(order_id(), sym, 1, 5, round(rng.uniform(70, 110), 2), 'SymDet', 'CNC')
                fill(order_id(), sym, -1, 5, round(rng.uniform(150, 900), 2), 'SymDet', 'CNC')
        if rng.random() < 0.25:                                  # an F&O round trip: never part of the figure
            fill(order_id(), None, 1, 75, 24000.0, 'SymDet', 'MARGIN', symbol='NSE:NIFTY26DECFUT')
            fill(order_id(), None, -1, 75, 24000.0 + rng.uniform(-200, 200), 'SymDet', 'MARGIN', symbol='NSE:NIFTY26DECFUT')
        self.db.commit()
        return fills, price

    @classmethod
    def counted(cls, f):
        return f['symbol'].endswith('-EQ') and f['product'] in cls.INTRADAY

    @classmethod
    def truth(cls, fills, price):
        """The account's cash-equity intraday P&L from ALL its fills, open quantity marked at the price."""
        per = {}
        for f in fills:
            if not cls.counted(f):
                continue
            sym = f['symbol'][4:-3]
            p = per.setdefault(sym, [0.0, 0])
            p[0] += -f['side'] * f['qty'] * f['price']; p[1] += f['side'] * f['qty']
        return sum(v + q * price[s] for s, (v, q) in per.items()), {s: q for s, (_, q) in per.items()}

    def snapshot(self, fills, price, rng, fault):
        true_total, net = self.truth(fills, price)
        per = {}
        for sym, q in net.items():
            per[sym] = {'realized': 0.0, 'unrealized': 0.0, 'net_qty': q, 'ltp': price[sym]}
        total = true_total
        if fault == 'no_realised':
            total = rng.choice((0.0, true_total / 2))
        elif fault == 'ltp_zero':
            for v in per.values():
                v['ltp'] = 0.0
            total = rng.choice((0.0, true_total + 500.0))
        elif fault == 'stale_ltp':
            for v in per.values():
                v['ltp'] = round(v['ltp'] * rng.uniform(0.8, 1.2), 2)
            total = true_total + rng.uniform(-2000, 2000)
        elif fault == 'empty':
            per, total = {}, 0.0
        elif fault == 'nan':
            total = float('nan')
        elif fault == 'failed':
            return None
        return {'ts': time.time(), 'eq_total': total, 'eq_per_symbol': per,
                'eq_net': {k: v['net_qty'] for k, v in per.items()}}

    def case(self, rng):
        """(fills, price, FYERS fault, book fault, positions read, trade book, price map) of one random case."""
        fy_faults = ('ok', 'ok', 'ok', 'no_realised', 'ltp_zero', 'stale_ltp', 'empty', 'nan', 'failed')
        tb_faults = ('ok', 'ok', 'ok', 'stale', 'truncated', 'empty', 'failed')
        fills, price = self.scenario(rng)
        ff, tf = rng.choice(fy_faults), rng.choice(tb_faults)
        snap = self.snapshot(fills, price, rng, ff)
        book = list(fills)
        if tf == 'stale':
            book = book[:max(0, len(book) - rng.randint(1, 3))]
        elif tf == 'truncated' and book:
            book.pop(rng.randrange(len(book)))
        elif tf == 'empty':
            book = []
        pm = dict(price) if rng.random() < 0.75 else {}
        # The app rows may be out of date about a stock (the reason the relief exists): a random error on one row.
        if rng.random() < 0.3:
            o = self.db.query(Order).filter(Order.status == 'closed').first()
            if o is not None:
                o.pnl = (o.pnl or 0.0) - rng.uniform(0, 6000); self.db.commit()
        return fills, price, ff, tf, snap, book, pm

    def test_property(self):
        rng = random.Random(20261217)
        lifted = unsafe = differ = 0
        for case in range(2500):
            fills, price, ff, tf, snap, book, pm = self.case(rng)

            def read_book(app_id, token, **kw):
                if tf == 'failed':
                    raise bo.OrderError('down')
                return [dict(f) for f in book]
            for d in (oe._RELIEF_BOOK, oe._RELIEF_EXTRA, oe._RELIEF_LAST, oe._RELIEF_PRICE_AT):
                d.clear()
            with patch.object(oe, '_broker_intraday', return_value=snap), patch.object(oe, '_book_hours', return_value=True), \
                    patch.object(oe, '_live_creds', return_value=('A', 'T')), \
                    patch.object(oe, '_manual_positions', return_value={}), patch.object(oe, '_fyers_held', return_value={}), \
                    patch.object(bo, 'fetch_tradebook_fills', side_effect=read_book):
                old = golden_day_pnl(self.db, self.user, pm)                    # the old rule, frozen
                tag = f'case {case} fyers={ff} book={tf}'
                self.assertTrue(same_float(oe._day_pnl(self.db, self.user, pm), old), tag)      # bit-identical
                new = oe._day_pnl(self.db, self.user, pm, LIMIT)
                gate = oe._account_gate(self.db, self.user, {}, CFG, CAP, pm)
                relief = oe._tradebook_relief(self.db, self.user, pm, self.rows_per(pm))
            old_block = old <= LIMIT
            self.assertEqual((gate[0], gate[2]), (new <= LIMIT, new <= LIMIT), tag)             # the gate follows the figure
            if same_float(new, old):
                continue
            differ += 1
            # The figure differs from the old rule: only ever the documented relief (which may also be WORSE than
            # the rows' figure - then the block simply stays).
            self.assertTrue(old_block, tag)                                     # the old rule was blocking ...
            self.assertIsNotNone(relief, tag)                                   # ... the fills could be worked out ...
            self.assertTrue(any(not oe._app_tagged(f['tag']) and self.counted(f) for f in book), tag)   # ... a hand fill
            self.assertTrue(snap is not None and math.isfinite(snap['eq_total']) and snap['eq_total'] > LIMIT, tag)
            self.assertAlmostEqual(new, min(relief, snap['eq_total']), places=6, msg=tag)
            if new > LIMIT:
                lifted += 1
                self.assertGreater(relief, LIMIT, tag)                          # BOTH figures above the limit
                true_total, _ = self.truth(fills, price)
                if (ff == 'ok' or tf == 'ok') and pm:                           # at most one faulty source
                    if not true_total > LIMIT - 1.0:
                        unsafe += 1
                    self.assertGreater(true_total, LIMIT - 1.0, tag)            # the account really is above it
        self.assertGreater(lifted, 30)                                          # the property was exercised
        self.assertGreater(differ, lifted)
        self.assertEqual(unsafe, 0)

    def rows_per(self, pm):
        per = {}
        for o in self.db.query(Order).all():
            sym = o.symbol[4:-3]
            sgn = 1 if o.side == 'LONG' else -1
            if o.status == 'closed':
                v = o.pnl or 0.0
            else:
                v = (o.booked_pnl or 0.0)
                if pm.get(sym):
                    v += (pm[sym] - o.fill_price) * (o.qty - (o.booked_qty or 0)) * sgn
            per[sym] = per.get(sym, 0.0) + v
        return per


if __name__ == '__main__':
    unittest.main()
