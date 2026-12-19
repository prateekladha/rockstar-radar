"""ONE BOOK (owner's decision 2026-12-16): the FYERS intraday account is one book. Every cash-equity intraday position,
whoever placed it, is managed, shown and squared off by the platform, and its P&L is FYERS's.

Against the scriptable fake broker in its strict real-account mode (SL-M stops become SL-Limit, a modify must carry
the order's real type) and a real SQLite session, like tests/test_manual_trades.py."""
import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server import broker_orders as bo
from server import order_engine as oe
from server.models import Base, Order, SwingBars, User
from tests.fake_fyers import FakeFyers, CANCELLED, WORKING

X, Y = 'NSE:X-EQ', 'NSE:Y-EQ'
BUY, SELL = 1, -1


class OneBookTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()
        self.fy = FakeFyers(ltp=100.0)
        self.fy.auto_fill_market = False
        self.fy.stop_limit_conversion = True; self.fy.strict_modify_type = True
        # Every order in these tests is PLACED at 11:00 IST today, whatever the wall clock says: hours before the
        # square-off times the tests patch in (15:17 / 15:25) and before the 15:00 cut-off. (Stamped with the real
        # clock, the "placed before the cut-off" tests failed whenever the suite ran after 15:00.) A test about an
        # order placed at another time sets its orderDateTime itself.
        from radar.utils import now_ist as _now_ist
        self.fy.order_time = _now_ist().replace(hour=11, minute=0, second=0).strftime('%d-%b-%Y %H:%M:%S')
        bo._GOVS.clear(); bo._BREAKERS.clear(); bo._FUNDS_CACHE.clear(); bo._PNL_CACHE.clear()
        bo._FUNDS_EVENT_AT.clear(); bo._MANUAL_WORKING.clear(); bo.OWN_LEG_QTY.clear()
        for d in (oe._ALERTED, oe._STOP_LEG_REJECTS, oe._ENTRY_COOLDOWN, oe._STOP_PLACE_REFUSALS, oe._EXIT_REFUSED,
                  oe._OWN_CANCELS, oe._SWEEP_DIRTY, oe._BOOK_SEEN, oe._PART_CLOSE_SEEN, oe._BOOK_ONLY_AT,
                  oe._USER_FILL_SEEN, oe._CAP_ZERO, oe._COVERED_BY_USER,
                  oe._COVER_ALERTS, oe._BOOK_URGENT, oe._ROW_LEGS, oe._FLAT_SEEN, oe._HELD_RAISE, oe._UNKNOWN_HOLD,
                  oe._TRUE_PRICED, oe._ABSORB_MISMATCH, oe._REDRIVE_AT, oe._CLOSE_ALL_SEEN, oe._FLAT_STOCK_SEEN, oe._SQ_ENTRIES,
                  oe._SQ_ENTRY_RUN, oe._SOCKET_OCO, oe._FLAT_WAITS, oe._STOP_REJECT_AT, oe._STOP_WORKING_SINCE, oe._HAND_STOP_ROWS):
            d.clear()
        own = Mock(app_id='A', token_enc=b'x')
        self.alerts = Mock()
        self._patches = [
            patch.object(bo, '_model', return_value=self.fy),
            patch.object(bo, '_valkey_client', return_value=None),
            patch.object(oe.scanners, '_own_broker', return_value=own),
            patch.object(oe.scanners, '_token_is_fresh_today', return_value=True),
            patch('server.crypto.decrypt', return_value='T'),
            patch.object(oe, '_one_book', return_value=True),
            patch.object(oe, '_book_hours', return_value=True),            # tests run at any clock time
            patch('server.notifications.notify_trade_alert', self.alerts),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.db.close(); self.engine.dispose()

    # ---- helpers ---------------------------------------------------------------------------------------
    def open_app_long(self, sym='X', qty=10, entry=100.0, stop=95.0, target=None, age=60):
        o = oe._place_auto_order(self.db, self.user, symbol=sym, side='LONG', qty=qty, entry=entry, stop=stop,
                                 target=target, order_type='market', source='auto', margin_used=0.0,
                                 note='t', sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], entry)
        self.sync()
        r = self.row(o)
        r.filled_at = datetime.utcnow() - timedelta(seconds=age)       # older than the position-read lag
        self.db.commit()
        bo._PNL_CACHE.clear()
        return r

    def rows(self, **kw):
        self.db.expire_all()
        return self.db.query(Order).filter_by(user_id=self.user.id, **kw).all()

    def sync(self):
        """One engine pass for the user (a fresh positions snapshot each time, as ~45 s apart in real life)."""
        bo._PNL_CACHE.clear()
        live = self.rows(mode='live')
        rows = [o for o in live if o.status in ('pending', 'open')]
        oe._sync_live(self.db, self.user, rows)
        self.db.commit()

    def passes(self, n):
        for _ in range(n):
            self.sync()

    def age_rows(self, seconds=60):
        """Let FYERS-placed rows age past the position-read lag (as a minute of real time would)."""
        for r in self.rows(status='open'):
            r.filled_at = datetime.utcnow() - timedelta(seconds=seconds)
        self.db.commit()

    def row(self, o):
        self.db.expire_all()
        return self.db.get(Order, o.id)

    def fyers_rows(self, sym=None):
        return [r for r in self.rows(source='fyers') if sym is None or oe.watchpins.bare(r.symbol) == sym]

    def seed_atr(self, sym='Y', high=102.0, low=98.0, close=100.0):
        bars = [[f'2026-11-{d:02d}', close, high, low, close, 1000] for d in range(1, 16)]   # TR 4 -> ATR 4%
        self.db.add(SwingBars(symbol=f'NSE:{sym}-EQ', bars=json.dumps(bars))); self.db.commit()


class MergeTest(OneBookTest):
    def test_shares_added_in_fyers_merge_into_the_app_row_and_its_legs_cover_all_of_them(self):
        o = self.open_app_long(qty=3, stop=95.0, target=110.0)
        stop_id, tgt_id = o.stop_order_id, o.target_order_id
        self.assertEqual(self.fy.orders[stop_id]['type'], 4)                # SL-M became SL-Limit at FYERS
        self.fy.manual(X, BUY, 50, 101.0)                                    # GLENMARK: app 3 + manual 50
        self.sync()
        self.assertEqual(self.row(o).qty, 3)                                 # first sighting: nothing yet
        self.passes(3)
        r = self.row(o)
        self.assertEqual((r.status, r.qty, oe._remaining(r)), ('open', 53, 53))
        # The added 50's own fills (audit L-B, 2026-12-18) - not FYERS's netAvg, which is rounded to the paisa (100.94)
        self.assertAlmostEqual(r.fill_price, (3 * 100 + 50 * 101) / 53)
        self.assertIn('FYERS-PLACED QTY', r.note)
        self.assertEqual((r.stop_order_id, r.target_order_id), (stop_id, tgt_id))     # same legs, resized
        self.assertEqual((self.fy.orders[stop_id]['qty'], self.fy.orders[stop_id]['type']), (53, 4))
        self.assertEqual(self.fy.orders[tgt_id]['qty'], 53)
        self.assertEqual(self.fyers_rows(), [])                              # merged, not adopted as a 2nd row
        # P&L on all 53, equal to FYERS's
        self.fy.report_pnl = True; self.fy.ltp[X] = 104.0
        fy_unreal = self.fy._unreal(X, 'INTRADAY', lambda s, p: [x for x in self.fy.orders.values()
                                    if x['symbol'] == s and x['filledQty']], self._avg)
        # (within a paisa a share: FYERS's P&L is off its netAvg rounded to the paisa)
        self.assertAlmostEqual((104.0 - r.fill_price) * oe._remaining(r), fy_unreal, delta=0.01 * 53)

    def _avg(self, s, prod, side):
        f = [(x['filledQty'], x['tradedPrice']) for x in self.fy.orders.values()
             if x['symbol'] == s and x['filledQty'] and x['side'] == side]
        q = sum(a for a, _ in f)
        return round(sum(a * b for a, b in f) / q, 2) if q else 0

    def test_a_user_stop_for_the_added_shares_is_kept_and_the_platform_stop_covers_the_rest(self):
        o = self.open_app_long(qty=3, stop=95.0)
        self.fy.manual(X, BUY, 50, 100.0)
        mine = self.fy.manual_order(X, SELL, 50, type=4, stop=96.0, limit=95.5)
        self.passes(4)
        r = self.row(o)
        self.assertEqual(r.qty, 53)
        self.assertEqual(self.fy.orders[mine]['status'], WORKING)            # never cancelled by the platform
        self.assertEqual(self.fy.orders[r.stop_order_id]['qty'], 3)         # covers what theirs does not
        self.assertEqual(working_exit_qty(self.fy, X, SELL), 53)

    def test_a_square_off_after_a_merge_exits_the_whole_position(self):
        o = self.open_app_long(qty=3)
        self.fy.manual(X, BUY, 50, 100.0)
        self.passes(3)
        r = self.row(o)
        r.exit_order_id, r.exit_sent_at, r.exit_reason = oe._EXIT_WANTED, datetime.utcnow(), 'square_off'
        self.db.commit()
        self.sync()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{o.id}x1')], [53])


class AdoptTest(OneBookTest):
    def test_a_position_opened_in_fyers_with_its_own_stop_is_adopted_and_keeps_that_stop(self):
        self.fy.manual(Y, BUY, 50, 200.0)                                    # MARUTI 50, by hand
        sl = self.fy.manual_order(Y, SELL, 50, type=4, stop=194.0, limit=193.0)
        tgt = self.fy.manual_order(Y, SELL, 50, type=1, limit=215.0)
        self.sync()
        self.assertEqual(self.fyers_rows(), [])                              # seen once: not yet
        self.sync()
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.side, r.qty, r.fill_price, r.status, r.mode), ('LONG', 50, 200.0, 'open', 'live'))
        self.assertEqual((r.stop_order_id, r.stop, r.target_order_id, r.target), (sl, 194.0, tgt, 215.0))
        self.passes(3)
        self.assertEqual(self.fy.by_tag(f'rr{r.id}s'), [])                   # no second stop placed
        self.assertEqual(len(self.fyers_rows('Y')), 1)                       # never adopted twice
        self.assertEqual(self.fy.net(Y), 50)                                 # nothing was traded

    def test_a_position_opened_in_fyers_with_no_stop_gets_a_default_stop_of_half_the_daily_atr(self):
        self.seed_atr('Y')                                                   # ATR 4% of 100
        self.fy.manual(Y, BUY, 50, 100.0)
        self.passes(2)
        [r] = self.fyers_rows('Y')
        self.assertAlmostEqual(r.stop, 98.0)                                 # 100 - 0.5 x 4%
        self.assertIn('DEFAULT STOP', r.note)
        self.sync()
        [leg] = self.fy.by_tag(f'rr{r.id}s')
        self.assertEqual((leg['side'], leg['qty'], leg['type'], leg['stopPrice']), (SELL, 50, 4, 98.0))
        self.assertEqual(self.row(r).stop_order_id, leg['id'])

    def test_a_short_opened_in_fyers_gets_its_default_stop_above_and_one_percent_without_bars(self):
        self.fy.manual(Y, SELL, 30, 250.0)
        self.passes(3)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.side, r.qty), ('SHORT', 30))
        self.assertAlmostEqual(r.stop, 252.5)                                # 1%: no daily bars, noted
        self.assertIn('ATR unknown', r.note)
        [leg] = self.fy.by_tag(f'rr{r.id}s')
        self.assertEqual((leg['side'], leg['qty']), (BUY, 30))

    def test_the_default_stop_is_on_the_tick(self):
        self.db.add(SwingBars(symbol='NSE:Y-EQ', bars=json.dumps(
            [[f'2026-11-{d:02d}', 100, 103.33, 100, 101.11, 1] for d in range(1, 16)]))); self.db.commit()
        self.fy.manual(Y, BUY, 10, 123.37)
        self.passes(2)
        [r] = self.fyers_rows('Y')
        self.assertAlmostEqual(round(r.stop / 0.05) * 0.05, r.stop, places=6)

    def test_an_unfilled_fyers_order_is_shown_read_only_then_adopted_once_it_fills(self):
        oid = self.fy.manual_order(Y, BUY, 20, type=1, limit=99.0)
        self.sync()
        [w] = bo.manual_working(self.user.id)
        self.assertEqual((w['symbol'], w['side'], w['qty'], w['entry'], w['readonly'], w['source']),
                         (Y, 'LONG', 20, 99.0, True, 'fyers'))
        self.assertEqual(self.fyers_rows(), [])
        self.fy.fill(oid, 99.0)
        self.passes(2)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.qty, r.fill_price), (20, 99.0))
        self.sync()
        self.assertEqual([i for i in bo.manual_working(self.user.id) if i['symbol'] == Y and i['side'] == 'LONG'], [])
        # the adopted row's own stop leg is NOT shown as a FYERS working order
        self.assertFalse([i for i in bo.manual_working(self.user.id) if i['broker_order_id'] == self.row(r).stop_order_id])

    def test_a_cancelled_fyers_order_disappears_from_working_orders(self):
        oid = self.fy.manual_order(Y, BUY, 20, type=1, limit=99.0)
        self.sync()
        self.assertEqual(len(bo.manual_working(self.user.id)), 1)
        self.fy.orders[oid]['status'] = CANCELLED
        self.sync()
        self.assertEqual(bo.manual_working(self.user.id), [])

    def test_working_orders_endpoint_lists_fyers_orders_read_only_for_the_live_book_only(self):
        from server.routers import trading
        self.fy.manual_order(Y, BUY, 20, type=1, limit=99.0)
        self.sync()
        with patch('server.order_engine._price_map', return_value={}):
            live = trading.working_orders(user=self.user, db=self.db, mode='live')
            paper = trading.working_orders(user=self.user, db=self.db, mode='paper')
            snap = trading.trades_snapshot(self.db, self.user, 'live')
        self.assertEqual([i['readonly'] for i in live['items']], [True])
        self.assertEqual(paper['items'], [])
        self.assertEqual([i['source'] for i in snap['working']['items']], ['fyers'])


class ReduceAndFlipTest(OneBookTest):
    def test_a_manual_part_sale_reduces_the_row_at_fyers_prices(self):
        o = self.open_app_long(qty=10)
        self.fy.manual(X, SELL, 4, 102.0)
        self.passes(4)
        r = self.row(o)
        self.assertEqual((r.status, oe._remaining(r), r.booked_qty), ('open', 6, 4))
        self.assertAlmostEqual(r.booked_pnl, 8.0)
        self.assertEqual(self.fy.orders[r.stop_order_id]['qty'], 6)
        self.assertEqual(self.fyers_rows(), [])

    def test_a_manual_flip_closes_the_row_and_adopts_the_opposite_position_with_a_stop(self):
        o = self.open_app_long(qty=10)
        self.fy.manual(X, SELL, 15, 99.0)                                    # net -5
        self.passes(2)
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason), ('closed', 'manual'))
        self.passes(2)
        self.assertEqual(self.fyers_rows(), [])                              # a close newer than the read: wait
        r.closed_at = datetime.utcnow() - timedelta(seconds=60); self.db.commit()
        self.passes(3)
        [s] = self.fyers_rows('X')
        self.assertEqual((s.side, s.qty, s.status), ('SHORT', 5, 'open'))
        self.assertGreater(s.stop, 99.0)                                     # default stop above a short
        [leg] = self.fy.by_tag(f'rr{s.id}s')
        self.assertEqual((leg['side'], leg['qty']), (BUY, 5))
        self.assertEqual(self.fy.net(X), -5)                                 # the platform traded nothing
        self.assertNotIn('cannot tell', ' '.join(str(c) for c in self.alerts.call_args_list))


class CloseEverythingTest(OneBookTest):
    def adopt_y(self, qty=50, px=100.0):
        self.fy.manual(Y, BUY, qty, px)
        self.passes(3)
        [r] = self.fyers_rows('Y')
        return r

    def test_square_off_closes_every_intraday_position_including_adopted_ones(self):
        from radar.utils import now_ist
        o = self.open_app_long(qty=10)
        r = self.adopt_y()
        at = now_ist().replace(hour=15, minute=25)
        with patch('radar.utils.now_ist', return_value=at), \
             patch.object(oe.scanners, 'radar_state', return_value={}):
            oe._square_off_live(self.db)
        self.db.commit()
        self.sync()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{o.id}x1')], [10])
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{r.id}x1')], [50])
        for leg in (self.row(r).stop_order_id,):
            self.assertTrue(leg is None or self.fy.orders[leg]['status'] != WORKING)

    def test_the_daily_loss_limit_closes_everything_intraday(self):
        o = self.open_app_long(qty=10)
        r = self.adopt_y(qty=100)
        self.fy.report_pnl = True
        self.fy.ltp[Y] = 50.0                                                # FYERS-placed position down 5,000
        bo._PNL_CACHE.clear()
        with patch.object(oe, '_trading_capital', return_value=100000.0), \
             patch.object(oe, '_price_map', return_value={'X': 100.0, 'Y': 50.0}):
            oe._loss_guard(self.db, {'daily_max_loss_pct': 3.0})
        self.db.commit()
        self.assertEqual(len(self.fy.by_tag(f'rr{o.id}x1')), 1)
        self.assertEqual(len(self.fy.by_tag(f'rr{r.id}x1')), 1)

    def test_the_loss_limit_alert_names_positions_not_yet_picked_up(self):
        self.open_app_long(qty=10)
        self.fy.report_pnl = True
        self.fy.manual(Y, BUY, 100, 100.0)
        self.fy.ltp[Y] = 50.0
        bo._PNL_CACHE.clear()
        with patch.object(oe, '_trading_capital', return_value=100000.0), \
             patch.object(oe, '_price_map', return_value={'X': 100.0}):
            oe._loss_guard(self.db, {'daily_max_loss_pct': 3.0})
        texts = ' '.join(str(c) for c in self.alerts.call_args_list)
        self.assertIn('Closing EVERY intraday position', texts)
        self.assertIn('Y +100', texts)


class PnlTest(OneBookTest):
    def test_row_and_account_pnl_equal_fyers(self):
        o = self.open_app_long(qty=3)
        self.fy.manual(X, BUY, 50, 101.0)
        self.fy.manual(Y, BUY, 40, 200.0)
        self.passes(4)
        self.fy.report_pnl = True
        self.fy.ltp[X], self.fy.ltp[Y] = 103.0, 197.0
        bo._PNL_CACHE.clear()
        snap = bo.broker_pnl_snapshot('A', 'T')
        mine = sum((self.fy.ltp[f'NSE:{oe.watchpins.bare(r.symbol)}-EQ'] - r.fill_price) * oe._remaining(r)
                   * (1 if r.side == 'LONG' else -1) for r in self.rows(status='open'))
        # (within a paisa a share: the rows hold the exact average of the fills, FYERS's P&L is off its netAvg rounded
        # to the paisa - 100.94 for 100.9434 here, 0.18 over 53 shares)
        self.assertAlmostEqual(mine, snap['eq_total'], delta=0.01 * 93)
        self.assertEqual({oe.watchpins.bare(r.symbol): r.qty for r in self.rows(status='open')}, {'X': 53, 'Y': 40})
        self.assertEqual(self.row(o).qty, 53)


class SafetyTest(OneBookTest):
    def test_the_apps_own_fills_are_never_taken_for_fyers_trades(self):
        self.open_app_long(qty=10, age=1)                                    # just filled: inside the read lag
        o2 = oe._place_auto_order(self.db, self.user, symbol='Y', side='LONG', qty=5, entry=100.0, stop=95.0,
                                  target=None, order_type='market', source='auto', margin_used=0.0, note='t',
                                  sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        self.fy.fill(self.fy.by_tag(f'rr{o2.id}')[0]['id'], 100.0)           # filled at FYERS, not yet synced
        self.passes(5)
        self.assertEqual(self.fyers_rows(), [])
        self.assertEqual(sorted(r.qty for r in self.rows(status='open')), [5, 10])

    def test_an_empty_positions_reply_never_adopts_or_closes(self):
        o = self.open_app_long(qty=10)
        self.fy.manual(Y, BUY, 50, 100.0)
        self.sync()
        self.fy.empty_positions = True
        self.passes(3)
        self.assertEqual(self.fyers_rows(), [])
        self.assertEqual(self.row(o).status, 'open')

    def test_the_fresh_positions_read_must_agree_before_adopting(self):
        self.fy.manual(Y, BUY, 50, 100.0)
        self.sync()
        with patch.object(bo, 'fetch_positions', return_value={}):           # snapshot says 50, fresh read nothing
            self.sync()
        self.assertEqual(self.fyers_rows(), [])
        with patch.object(bo, 'fetch_positions', side_effect=bo.OrderError('down')):
            self.passes(2)
        self.assertEqual(self.fyers_rows(), [])
        self.passes(2)
        self.assertEqual(len(self.fyers_rows('Y')), 1)

    def test_a_restart_rebuilds_the_book_from_fyers_without_duplicates(self):
        o = self.open_app_long(qty=3)
        self.fy.manual(X, BUY, 50, 100.0)
        self.fy.manual(Y, BUY, 20, 100.0)
        self.passes(4)
        self.age_rows()
        before = sorted((oe.watchpins.bare(r.symbol), r.qty, r.source) for r in self.rows(status='open'))
        for d in (oe._BOOK_SEEN, oe._ALERTED, oe._PART_CLOSE_SEEN, oe._OWN_CANCELS):
            d.clear()                                                        # a new engine process
        bo.OWN_LEG_QTY.clear()
        self.passes(5)
        after = sorted((oe.watchpins.bare(r.symbol), r.qty, r.source) for r in self.rows(status='open'))
        self.assertEqual(before, after)
        self.assertEqual(after, [('X', 53, 'auto'), ('Y', 20, 'fyers')])
        self.assertEqual(self.row(o).qty, 53)

    def test_an_adopted_stock_blocks_new_app_entries_and_counts_as_a_position(self):
        self.fy.manual(Y, BUY, 20, 100.0)
        self.passes(3)
        self.assertEqual(len(self.fyers_rows('Y')), 1)
        self.age_rows()
        bo._PNL_CACHE.clear()
        ctx = oe._parity_ctx(self.db, self.user, {'paper_margin_gate': True})
        self.assertIn('Y', ctx[3])
        self.assertEqual(oe._slots_left(self.db, self.user, {'max_concurrent_positions': 2}, {}), 1)
        blocked, why, _ = oe._account_gate(self.db, self.user, {'max_concurrent_positions': 1}, {}, 100000.0, {})
        self.assertTrue(blocked)

    def test_a_live_account_with_no_platform_rows_still_gets_its_book_picked_up(self):
        from radar.utils import now_ist
        self.fy.manual(Y, BUY, 20, 100.0)
        at = now_ist().replace(hour=11, minute=0)
        with patch('radar.utils.now_ist', return_value=at), patch('radar.utils.is_market_day', return_value=True):
            for _ in range(3):
                bo._PNL_CACHE.clear(); oe._BOOK_ONLY_AT.clear()
                oe._book_only_passes(self.db, set())
        self.assertEqual(len(self.fyers_rows('Y')), 1)

    def test_flag_off_means_no_merge_and_no_adoption(self):
        o = self.open_app_long(qty=3)
        self.fy.manual(X, BUY, 50, 100.0)
        self.fy.manual(Y, BUY, 20, 100.0)
        with patch.object(oe, '_one_book', return_value=False):
            self.passes(4)
        self.assertEqual(self.row(o).qty, 3)
        self.assertEqual(self.fyers_rows(), [])


if __name__ == '__main__':
    unittest.main()



def working_exit_qty(fy, sym, side):
    """Unfilled quantity of every WORKING order on `side` in `sym` (what would trade if all of them executed)."""
    return sum(o['qty'] - o['filledQty'] for o in fy.orders.values()
               if o['symbol'] == sym and o['status'] == WORKING and o['side'] == side and o['type'] in (3, 4))


def working_target_qty(fy, sym, side):
    return sum(o['qty'] - o['filledQty'] for o in fy.orders.values()
               if o['symbol'] == sym and o['status'] == WORKING and o['side'] == side and o['type'] == 1)


class ReviewTwelveTest(OneBookTest):
    """Independent review 12 (2026-12-16): oversell into reverse positions and its relatives. Invariant: the working
    STOP quantity (and separately the working TARGET quantity) on a held stock never exceeds what is held - except an
    order of the user's own that is bigger than the holding (their entry), which is left alone and reported."""

    def test_A_two_user_stops_at_adoption_are_left_and_no_extra_stop_is_placed(self):
        self.fy.manual(Y, BUY, 100, 100.0)
        s1 = self.fy.manual_order(Y, SELL, 50, type=4, stop=97.0, limit=96.5)
        s2 = self.fy.manual_order(Y, SELL, 50, type=4, stop=95.0, limit=94.5)
        self.passes(5); self.age_rows(); self.passes(3)
        [r] = self.fyers_rows('Y')
        self.assertIsNone(r.stop_order_id)                                   # ambiguous: neither adopted
        self.assertEqual([self.fy.orders[s]['status'] for s in (s1, s2)], [WORKING, WORKING])
        self.assertEqual(self.fy.by_tag(f'rr{r.id}s'), [])                  # theirs cover all 100
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 100)
        self.assertIn('left untouched', ' '.join(str(c) for c in self.alerts.call_args_list))

    def test_A2_when_the_user_cancels_one_of_them_the_platform_covers_the_gap(self):
        self.fy.manual(Y, BUY, 100, 100.0)
        s1 = self.fy.manual_order(Y, SELL, 50, type=4, stop=97.0, limit=96.5)
        self.fy.manual_order(Y, SELL, 50, type=4, stop=95.0, limit=94.5)
        self.passes(5); self.age_rows()
        self.fy.orders[s1]['status'] = CANCELLED
        self.passes(2)
        [r] = self.fyers_rows('Y')
        [leg] = self.fy.by_tag(f'rr{r.id}s')
        self.assertEqual(leg['qty'], 50)
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 100)

    def test_B_a_part_filled_user_target_is_not_adopted_and_nothing_oversells(self):
        self.fy.manual(Y, BUY, 100, 100.0)
        t = self.fy.manual_order(Y, SELL, 100, type=1, limit=105.0)
        self.fy.fill(t, 105.0, qty=30)
        self.passes(5); self.age_rows(); self.passes(3)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.qty, oe._remaining(r)), (70, 70))
        self.assertIsNone(r.target_order_id)
        [leg] = self.fy.by_tag(f'rr{r.id}s')
        self.assertEqual(leg['qty'], 70)                                     # the stop covers all that is held
        self.assertEqual(self.fy.orders[t]['status'], WORKING)               # theirs untouched
        self.assertLessEqual(working_target_qty(self.fy, Y, SELL), 70)

    def test_C_merge_never_cancels_the_users_stop_even_when_a_resize_fails(self):
        o = self.open_app_long(qty=10, stop=95.0)
        self.fy.manual(X, BUY, 50, 100.0)
        mine = self.fy.manual_order(X, SELL, 50, type=4, stop=96.0, limit=95.5)
        self.fy.modify_order = lambda data: {'s': 'error', 'code': -50, 'message': 'Invalid input'}
        self.passes(6)
        self.assertEqual(self.row(o).qty, 60)
        self.assertEqual(self.fy.orders[mine]['status'], WORKING)
        self.assertEqual(working_exit_qty(self.fy, X, SELL), 60)
        self.assertNotIn('cancelled', ' '.join(str(c) for c in self.alerts.call_args_list))

    def test_C3_a_merge_with_no_user_stop_resizes_the_platform_stop_to_everything(self):
        o = self.open_app_long(qty=10, stop=95.0)
        self.fy.manual(X, BUY, 50, 100.0)
        self.passes(6)
        r = self.row(o)
        self.assertEqual((r.qty, self.fy.orders[r.stop_order_id]['qty']), (60, 60))

    def test_several_app_rows_and_an_unassignable_difference_alert_once_and_change_nothing(self):   # (c)
        o1 = self.open_app_long(qty=10, stop=95.0)
        o2 = oe._place_auto_order(self.db, self.user, symbol='X', side='LONG', qty=5, entry=100.0, stop=95.0,
                                  target=None, order_type='market', source='auto_smc', margin_used=0.0, note='t',
                                  sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        self.fy.fill(self.fy.by_tag(f'rr{o2.id}')[0]['id'], 100.0)
        self.sync(); self.age_rows()
        self.fy.manual(X, BUY, 20, 100.0)
        before = dict(self.fy.orders)
        n = self.fy.place_calls
        self.passes(6)
        self.assertEqual((self.row(o1).qty, self.row(o2).qty), (10, 5))
        self.assertEqual(self.fyers_rows(), [])
        self.assertEqual(self.fy.place_calls, n)                             # no order sent
        self.assertEqual(set(self.fy.orders), set(before))
        unclear = [c for c in self.alerts.call_args_list if 'cannot tell' in str(c)]
        self.assertEqual(len(unclear), 1)

    def test_F_a_part_filled_app_target_plus_a_manual_add_counts_right(self):
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        r = self.row(o)
        self.fy.fill(r.target_order_id, 110.0, qty=4)                       # part-filled, not yet booked
        self.fy.manual(X, BUY, 50, 100.0)
        self.passes(4)
        self.fy.orders[r.target_order_id]['status'] = CANCELLED              # the rest of the target goes
        self.passes(8)
        r = self.row(o)
        self.assertEqual(oe._remaining(r), self.fy.net(X))                   # 56 = 10 - 4 + 50
        self.assertEqual(self.fy.orders[r.stop_order_id]['qty'], 56)

    def test_G_a_raised_platform_stop_is_kept_while_the_merge_is_being_confirmed(self):
        o = self.open_app_long(qty=10, stop=95.0)
        r = self.row(o)
        self.fy.manual(X, BUY, 50, 100.0)
        self.fy.orders[r.stop_order_id]['qty'] = 60
        seen = []
        for _ in range(5):
            self.sync(); seen.append(self.fy.orders[r.stop_order_id]['qty'])
        self.assertEqual(seen, [60] * 5)
        self.assertEqual(self.row(o).qty, 60)

    def test_H_a_user_order_bigger_than_the_holding_is_left_alone_and_the_stop_still_placed(self):
        self.fy.manual(Y, BUY, 50, 100.0)
        t = self.fy.manual_order(Y, SELL, 150, type=1, limit=105.0)
        self.passes(5); self.age_rows(); self.passes(2)
        [r] = self.fyers_rows('Y')
        self.assertNotEqual(r.target_order_id, t)
        self.assertEqual((self.fy.orders[t]['qty'], self.fy.orders[t]['status']), (150, WORKING))
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 50)
        self.assertIn('bigger than the holding', ' '.join(str(c) for c in self.alerts.call_args_list))

    def test_I_a_stop_placed_in_fyers_after_adoption_takes_over_and_the_platform_stop_goes(self):
        self.seed_atr('Y')
        self.fy.manual(Y, BUY, 50, 100.0)
        self.passes(4)
        [r] = self.fyers_rows('Y')
        [ours] = self.fy.by_tag(f'rr{r.id}s')
        self.age_rows()
        mine = self.fy.manual_order(Y, SELL, 50, type=4, stop=97.0, limit=96.5)
        self.passes(3)
        self.assertEqual(self.fy.orders[mine]['status'], WORKING)
        self.assertNotEqual(self.fy.orders[ours['id']]['status'], WORKING)
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 50)
        self.fy.orders[mine]['status'] = CANCELLED                           # ...and if they cancel it again
        self.passes(2)
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 50)

    def test_J_raising_the_adopted_stop_with_a_manual_add(self):
        self.fy.manual(Y, BUY, 50, 100.0)
        sl = self.fy.manual_order(Y, SELL, 50, type=4, stop=97.0, limit=96.5)
        self.passes(4); self.age_rows()
        self.fy.manual(Y, BUY, 50, 100.0)
        self.fy.orders[sl]['qty'] = 100
        self.passes(6)
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.qty, self.fy.orders[sl]['qty']), (100, 100))
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 100)

    def test_L_a_user_short_entry_stop_bigger_than_the_long_is_left_and_reported(self):
        self.fy.manual(Y, BUY, 50, 100.0)
        sl = self.fy.manual_order(Y, SELL, 100, type=4, stop=95.0, limit=94.5)
        self.passes(5); self.age_rows(); self.passes(2)
        [r] = self.fyers_rows('Y')
        self.assertNotEqual(r.stop_order_id, sl)
        self.assertEqual((self.fy.orders[sl]['qty'], self.fy.orders[sl]['status']), (100, WORKING))
        [leg] = self.fy.by_tag(f'rr{r.id}s')
        self.assertEqual(leg['qty'], 50)

    def test_f_entry_rule_never_takes_an_opposite_stop_as_the_positions_stop(self):
        with patch.object(oe, '_opposite_stop_rule', return_value='entry'):
            self.fy.manual(Y, BUY, 50, 100.0)
            sl = self.fy.manual_order(Y, SELL, 50, type=4, stop=97.0, limit=96.5)
            self.passes(5)
            [r] = self.fyers_rows('Y')
            self.assertNotEqual(r.stop_order_id, sl)
            self.assertEqual(self.fy.orders[sl]['status'], WORKING)
            [leg] = self.fy.by_tag(f'rr{r.id}s')
            self.assertEqual(leg['qty'], 50)

    def test_M_a_failing_cancel_never_loses_protection(self):
        o = self.open_app_long(qty=10, stop=95.0)
        self.fy.manual(X, BUY, 50, 100.0)
        a = self.fy.manual_order(X, SELL, 50, type=4, stop=96.0, limit=95.5)
        with patch.object(bo, 'cancel_live_order', side_effect=bo.OrderError('down')):
            self.passes(4)
        self.passes(4)
        self.assertEqual(self.row(o).qty, 60)
        self.assertEqual(self.fy.orders[a]['status'], WORKING)
        self.assertEqual(working_exit_qty(self.fy, X, SELL), 60)

    def test_a_default_stop_beyond_the_price_is_clamped_not_exited(self):
        self.seed_atr('Y')
        self.fy.manual(Y, BUY, 50, 100.0)
        self.fy.ltp[Y] = 97.0                                                # already below 100 - 2%
        self.passes(4)
        [r] = self.fyers_rows('Y')
        self.assertLess(r.stop, 97.0)
        self.assertGreater(r.stop, 96.8)
        self.assertEqual(self.fy.by_tag(f'rr{r.id}x1'), [])
        [leg] = self.fy.by_tag(f'rr{r.id}s')
        self.assertLess(leg['stopPrice'], 97.0)

    def test_a_refused_stop_never_market_exits_a_fyers_position(self):
        self.fy.manual(Y, BUY, 50, 100.0)
        self.passes(2)
        [r] = self.fyers_rows('Y')
        self.fy.fail_next = ['reject'] * 10
        self.passes(6)
        self.assertEqual(self.fy.by_tag(f'rr{r.id}x1'), [])
        self.assertEqual(self.row(r).status, 'open')
        self.assertIn('NOT being closed', ' '.join(str(c) for c in self.alerts.call_args_list))

    def test_a_second_merge_is_reported_too(self):
        o = self.open_app_long(qty=3)
        self.fy.manual(X, BUY, 10, 100.0)
        self.passes(3); self.age_rows()
        self.fy.manual(X, BUY, 20, 100.0)
        self.passes(3)
        self.assertEqual(self.row(o).qty, 33)
        self.assertEqual(sum('now part of this position' in str(c) for c in self.alerts.call_args_list), 2)

    def test_a_live_user_with_only_paper_rows_is_not_skipped_by_the_book_pass_even_without_live_sync(self):
        self.db.add(Order(user_id=self.user.id, symbol='Z', side='LONG', qty=1, entry=1.0, status='open',
                          mode='paper', source='auto')); self.db.commit()
        quiet = dict.fromkeys(('_auto_trade', '_auto_trade_smc', '_expire_awaiting', '_loss_guard', '_square_off_paper',
                               '_square_off_live', '_square_off_sim'), 0)
        with patch.multiple(oe, **{k: Mock(return_value=v) for k, v in quiet.items()}), \
             patch.object(oe, '_book_only_passes') as book, patch.object(oe, '_price_map', return_value={}), \
             patch.object(oe, 'process_paper', return_value=False), patch.object(oe, '_sync_live', return_value=0), \
             patch('server.capital.refresh_all'):
            oe.tick(self.db, live_sync=False)
        book.assert_called_once()
        self.assertNotIn(self.user.id, book.call_args.args[1])              # paper rows do not make it "busy"

    def test_mirrored_exit_orders_are_labelled_as_exits(self):
        self.fy.manual(Y, BUY, 50, 100.0)
        self.fy.manual_order(Y, SELL, 150, type=1, limit=105.0)
        self.fy.manual_order(X, BUY, 10, type=1, limit=99.0)
        self.passes(5); self.age_rows(); self.passes(2)
        kinds = {i['symbol']: i['kind'] for i in bo.manual_working(self.user.id)}
        self.assertEqual(kinds, {Y: 'exit', X: 'entry'})


class DeliveryUntouchedTest(OneBookTest):
    """(d) One book is INTRADAY/CO/BO cash equity only: delivery (CNC/MTF) and the swing strategy's orders are never
    adopted, merged, stopped or squared off."""

    def test_cnc_and_mtf_positions_and_orders_are_never_touched(self):
        from radar.utils import now_ist
        self.fy.manual(Y, BUY, 20, 100.0, product='CNC')
        self.fy.manual(X, BUY, 15, 100.0, product='MTF')
        cs = self.fy.manual_order(Y, SELL, 20, type=4, stop=95.0, limit=94.5, product='CNC')
        cl = self.fy.manual_order(X, BUY, 5, type=1, limit=99.0, product='CNC')
        n = self.fy.place_calls
        self.passes(5); self.age_rows(); self.passes(2)
        self.assertEqual(self.fyers_rows(), [])
        self.assertEqual(self.fy.place_calls, n)
        self.assertEqual((self.fy.orders[cs]['status'], self.fy.orders[cl]['status']), (WORKING, WORKING))
        self.assertEqual(bo.manual_working(self.user.id), [])
        at = now_ist().replace(hour=15, minute=25)
        with patch('radar.utils.now_ist', return_value=at), patch.object(oe.scanners, 'radar_state', return_value={}):
            oe._square_off_live(self.db)
        self.assertEqual(self.fy.place_calls, n)

    def test_an_intraday_position_next_to_a_cnc_holding_uses_only_the_intraday_quantity_and_orders(self):
        self.fy.manual(Y, BUY, 20, 100.0, product='CNC')
        self.fy.manual(Y, BUY, 10, 100.0)
        cs = self.fy.manual_order(Y, SELL, 20, type=4, stop=95.0, limit=94.5, product='CNC')
        self.passes(5)
        [r] = self.fyers_rows('Y')
        self.assertEqual(r.qty, 10)
        self.assertNotEqual(r.stop_order_id, cs)
        self.assertEqual(self.fy.orders[cs]['qty'], 20)
        [leg] = self.fy.by_tag(f'rr{r.id}s')
        self.assertEqual(leg['qty'], 10)

    def test_swing_orders_are_never_adopted_or_counted(self):
        sw = self.fy.place_order({'symbol': Y, 'qty': 12, 'type': 2, 'side': BUY, 'productType': 'CNC',
                                  'orderTag': 'sw7'})['id']
        self.fy.fill(sw, 100.0)
        swx = self.fy.place_order({'symbol': Y, 'qty': 12, 'type': 4, 'side': SELL, 'productType': 'CNC',
                                   'stopPrice': 90.0, 'limitPrice': 89.5, 'orderTag': 'sw7s'})['id']
        self.passes(5)
        self.assertEqual(self.fyers_rows(), [])
        self.assertEqual(self.fy.orders[swx]['status'], WORKING)


def all_exit_qty(fy, sym, side):
    """Every WORKING order on `side` in `sym`, stops and limits together."""
    return sum(o['qty'] - o['filledQty'] for o in fy.orders.values()
               if o['symbol'] == sym and o['status'] == WORKING and o['side'] == side)


class ReviewThirteenTest(OneBookTest):
    """Phase-2 review (2026-12-16): our own full-size leg must shrink when the user adds cover later; closing a whole
    position cancels the user's own exit orders first; the user's fills tighten our legs within a pass."""

    def adopt(self, qty=100, sym=Y, orders=()):
        self.seed_atr('Y')
        self.fy.manual(sym, BUY, qty, 100.0)
        ids = [self.fy.manual_order(sym, SELL, q, **kw) for q, kw in orders]
        self.passes(4); self.age_rows(); self.passes(2)
        return ids

    def square_off(self):
        from radar.utils import now_ist
        at = now_ist().replace(hour=15, minute=25)
        with patch('radar.utils.now_ist', return_value=at), patch.object(oe.scanners, 'radar_state', return_value={}):
            oe._square_off_live(self.db); self.db.commit()

    def test_N_a_partial_user_stop_added_later_shrinks_our_full_size_stop(self):
        self.adopt(100)
        self.fy.manual_order(Y, SELL, 40, type=4, stop=97.0, limit=96.5)
        self.passes(2)
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 100)

    def test_N2_a_merged_row_then_a_user_stop_for_the_added_shares(self):
        o = self.open_app_long(qty=10, stop=95.0)
        self.fy.manual(X, BUY, 50, 100.0)
        self.passes(5)
        self.assertEqual(self.row(o).qty, 60)
        self.fy.manual_order(X, SELL, 50, type=4, stop=96.0, limit=95.5)
        self.passes(2)
        self.assertEqual(working_exit_qty(self.fy, X, SELL), 60)
        self.assertEqual(self.fy.orders[self.row(o).stop_order_id]['qty'], 10)

    def test_N_after_a_restart_our_leg_is_still_recognised_as_ours(self):
        self.adopt(100)
        bo.OWN_LEG_QTY.clear()
        self.fy.manual_order(Y, SELL, 40, type=4, stop=97.0, limit=96.5)
        self.passes(2)
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 100)

    def test_O_square_off_cancels_the_users_own_stops_first_then_exits(self):
        ids = self.adopt(100, orders=[(50, dict(type=4, stop=97.0, limit=96.5)), (50, dict(type=4, stop=95.0, limit=94.5))])
        [r] = self.fyers_rows('Y')
        self.fy.auto_fill_market = True
        self.square_off(); self.sync()
        exits = self.fy.by_tag(f'rr{r.id}x1')
        self.assertEqual([self.fy.orders[i]['status'] for i in ids], [CANCELLED, CANCELLED])
        self.assertEqual([e['qty'] for e in exits], [100])
        for _ in range(3):
            self.square_off(); self.sync()
        self.assertEqual(self.fy.net(Y), 0)
        self.assertEqual(all_exit_qty(self.fy, Y, SELL), 0)
        self.assertIn('are being cancelled first', ' '.join(str(c) for c in self.alerts.call_args_list))

    def test_O_the_exit_is_never_sent_while_a_user_order_is_still_working(self):
        ids = self.adopt(100, orders=[(50, dict(type=4, stop=97.0, limit=96.5)), (50, dict(type=4, stop=95.0, limit=94.5))])
        [r] = self.fyers_rows('Y')
        self.fy.cancel_lag_reads = 3                                         # FYERS shows the cancel late
        self.fy.auto_fill_market = True
        self.square_off()
        self.assertEqual(self.fy.by_tag(f'rr{r.id}x1'), [])                 # waits: theirs still listed working
        self.assertLessEqual(all_exit_qty(self.fy, Y, SELL), 100)
        for _ in range(5):
            self.square_off(); self.sync()
        self.assertEqual(self.fy.net(Y), 0)
        self.assertEqual(all_exit_qty(self.fy, Y, SELL), 0)

    def test_O_a_user_order_that_fills_while_being_cancelled_shrinks_the_exit(self):
        ids = self.adopt(100, orders=[(50, dict(type=4, stop=97.0, limit=96.5)), (50, dict(type=4, stop=95.0, limit=94.5))])
        [r] = self.fyers_rows('Y')
        self.fy.fill(ids[0], 97.0, qty=20)                                   # triggered and part-filled
        self.fy.auto_fill_market = True
        for _ in range(4):
            self.square_off(); self.sync()
        self.assertEqual(self.fy.net(Y), 0)                                  # never a reverse short
        self.assertEqual([e['qty'] for e in self.fy.by_tag(f'rr{r.id}x1')], [80])

    def test_O2_app_row_square_off_with_a_user_stop_for_merged_shares(self):
        o = self.open_app_long(qty=10, stop=95.0)
        self.fy.manual(X, BUY, 50, 100.0)
        mine = self.fy.manual_order(X, SELL, 50, type=4, stop=96.0, limit=95.5)
        self.passes(5)
        self.fy.auto_fill_market = True
        for _ in range(4):
            self.square_off(); self.sync()
        self.assertEqual(self.fy.net(X), 0)
        self.assertEqual(all_exit_qty(self.fy, X, SELL), 0)
        self.assertEqual(self.fy.orders[mine]['status'], CANCELLED)

    def test_P_a_user_target_fill_shrinks_our_stop_on_the_next_pass(self):
        ids = self.adopt(100, orders=[(50, dict(type=1, limit=105.0)), (50, dict(type=1, limit=110.0))])
        [r] = self.fyers_rows('Y')
        self.assertIsNone(r.target_order_id)                                 # two: neither adopted
        self.fy.fill(ids[0], 105.0)                                          # the user's target sold 50
        self.sync()
        self.assertLessEqual(working_exit_qty(self.fy, Y, SELL), self.fy.net(Y))
        self.assertIn(self.user.id, oe._BOOK_URGENT)

    def test_F2_a_resting_part_filled_app_target_does_not_block_the_merge(self):
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        r = self.row(o)
        self.fy.fill(r.target_order_id, 110.0, qty=4)
        self.fy.manual(X, BUY, 50, 100.0)
        self.passes(6)
        r = self.row(o)
        self.assertEqual(r.qty, 60)
        self.assertLessEqual(self.fy.orders[r.stop_order_id]['qty'], self.fy.net(X))
        self.assertEqual(self.fy.orders[r.stop_order_id]['qty'], 56)

    def test_a_triggered_user_stop_counts_as_stop_cover(self):
        ids = self.adopt(100)
        [r] = self.fyers_rows('Y')
        trig = self.fy.manual_order(Y, SELL, 100, type=1, limit=99.0)       # a stop-limit that has triggered
        self.fy.ltp[Y] = 99.5
        self.passes(2)
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 0)             # ours goes: theirs is executing
        self.assertEqual(self.fy.orders[trig]['status'], WORKING)

    def test_R_user_stops_adding_up_to_more_than_held_are_reported_once(self):
        self.adopt(100, orders=[(60, dict(type=4, stop=97.0, limit=96.5)), (60, dict(type=4, stop=95.0, limit=94.5))])
        self.passes(3)
        self.assertEqual(sum('add up to more than' in str(c) for c in self.alerts.call_args_list), 1)

    def test_a_row_whose_stop_is_all_the_users_is_not_synced_every_pass(self):
        self.adopt(100, orders=[(50, dict(type=4, stop=97.0, limit=96.5)), (50, dict(type=4, stop=95.0, limit=94.5))])
        [r] = self.fyers_rows('Y')
        self.passes(1)
        self.assertIsNone(self.row(r).stop_order_id)
        self.assertIn(r.id, oe._COVERED_BY_USER)


class ReviewFourteenTest(OneBookTest):
    """Third-pass review: the exit is capped by the user's fills the order book shows (positions may lag), and a young
    row follows the user's fills too."""
    adopt = ReviewThirteenTest.adopt
    square_off = ReviewThirteenTest.square_off

    def test_U2_a_user_fill_during_the_cancel_shrinks_the_exit_even_with_a_lagging_positions_read(self):
        from tests.fake_fyers import FILLED
        ids = self.adopt(100, orders=[(50, dict(type=4, stop=97.0, limit=96.5)), (30, dict(type=4, stop=95.0, limit=94.5))])
        real = self.fy.cancel_order
        def cancel(data):
            if str(data.get('id')) == ids[0]:
                self.fy.fill(ids[0], 97.0)                                   # it fills instead of cancelling
                return {'s': 'error', 'code': -51, 'message': 'order not cancellable'}
            return real(data)
        self.fy.cancel_order = cancel
        self.fy.auto_fill_market = True
        real_fp = bo.fetch_positions
        stale = {'Y': {'net_qty': 100, 'last_price': 100.0}}
        n = {'k': 0}
        def fp(*a, **k):
            n['k'] += 1
            return stale if n['k'] <= 1 and self.fy.orders[ids[0]]['status'] == FILLED else real_fp(*a, **k)
        with patch.object(bo, 'fetch_positions', side_effect=fp):
            self.square_off()
        self.sync()
        self.assertEqual(self.fy.net(Y), 0)                                  # never a reverse short

    def test_Y_a_young_row_whose_user_targets_fill_it_drops_its_stop(self):
        ids = self.adopt(100, orders=[(50, dict(type=1, limit=105.0)), (50, dict(type=1, limit=110.0))])
        r = self.fyers_rows('Y')[0]
        r.filled_at = datetime.utcnow(); self.db.commit()                    # adopted just now
        for i in ids:
            self.fy.fill(i, None)
        self.passes(3)
        self.assertEqual(self.fy.net(Y), 0)
        self.assertEqual(working_exit_qty(self.fy, Y, SELL), 0)
        self.assertEqual(self.row(r).status, 'closed')

    def test_W_an_adopted_user_stop_part_filling_during_square_off_is_not_counted_twice(self):
        # The adopted stop IS the row's leg: its 40 fill is booked on the row when the leg is dropped, so the exit
        # must not also subtract it as "the user's own" fill - one exit for the 60 left, account flat, no bogus alert.
        ids = self.adopt(100, orders=[(100, dict(type=4, stop=97.0, limit=96.5))])
        r = self.fyers_rows('Y')[0]
        self.assertEqual(r.stop_order_id, ids[0])
        real = self.fy.cancel_order
        def cancel(data):
            if str(data.get('id')) == ids[0] and self.fy.orders[ids[0]]['filledQty'] == 0:
                self.fy.fill(ids[0], 97.0, qty=40)                           # triggered, 40 filled, then the cancel lands
            return real(data)
        self.fy.cancel_order = cancel
        self.fy.auto_fill_market = True
        self.square_off(); self.sync()
        exits = [o['qty'] for o in self.fy.orders.values() if 'x' in str(o.get('orderTag') or '')]
        self.assertEqual(exits, [60])
        self.assertEqual(self.fy.net(Y), 0)
        self.assertNotIn('closed by your own FYERS orders', self.row(r).note or '')


class RaisedLegBeforeMergeTest(OneBookTest):
    """Final review: the user buys shares by hand and raises the app's legs in FYERS before the merge confirms
    ("your quantity wins" is OFF with one book - one book owns this)."""

    def setUp(self):
        super().setUp()
        oe._HELD_RAISE.clear()

    def _raise(self, o, q):
        r = self.row(o)
        self.fy.orders[r.stop_order_id]['qty'] = q
        self.fy.orders[r.target_order_id]['qty'] = q

    def _slow(self):
        live = [o for o in self.rows(mode='live') if o.status in ('pending', 'open')]
        oe._sync_live(self.db, self.user, live); self.db.commit()

    def _working(self, sym, types):
        from tests.fake_fyers import WORKING
        return sum(x['qty'] - x['filledQty'] for x in self.fy.orders.values()
                   if x['symbol'] == sym and x['status'] == WORKING and x['side'] == SELL and x['type'] in types)

    def test_a_raised_stop_filling_the_users_shares_too_is_not_an_overfill(self, proven=True):
        o = self.open_app_long(qty=3, stop=95.0, target=110.0)
        m = self.fy.manual(X, BUY, 50, 100.0)
        if not proven:                                                       # FYERS gives no price for the added shares
            self.fy.orders[m]['tradedPrice'] = 0
            self.fy.trades[:] = [t for t in self.fy.trades if t['orderNumber'] != m]
        self._raise(o, 53)
        r = self.row(o)                                                      # fills before any merge pass
        self.fy.trigger_stop(r.stop_order_id); self.fy.fill(r.stop_order_id, 95.0)
        for _ in range(3):
            self._slow()
        self.assertEqual(self.fy.net(X), 0)
        for _ in range(3):                                                   # prod passes closed live rows too (sweep)
            bo._PNL_CACHE.clear()
            oe._sync_live(self.db, self.user, self.rows(mode='live')); self.db.commit()
        texts = [str(c.args[-1]) for c in self.alerts.call_args_list]
        self.assertFalse(any('reverse position' in t.lower() for t in texts), texts)
        self.assertNotIn('OVERFILL', self.row(o).note or '')
        self.fy.manual(X, SELL, 20, 100.0)                                   # a deliberate short later the same day
        for _ in range(3):
            bo._PNL_CACHE.clear()
            oe._sync_live(self.db, self.user, self.rows(mode='live')); self.db.commit()
        texts = [str(c.args[-1]) for c in self.alerts.call_args_list]
        self.assertFalse(any('reverse position' in t.lower() for t in texts), texts)
        # 2026-12-18 (owner's FORCEMOT case): when the order book proves the added shares' price the row takes them in
        # at the close (AbsorbAddAtCloseTest); unproven, it is the old "also closed N of your own shares" close.
        want = 'now includes the 50 shares you added in FYERS' if proven else 'also closed 50 of your own shares'
        self.assertTrue(any(want in t for t in texts), texts)
        self.assertEqual((self.row(o).status, self.row(o).qty), ('closed', 53 if proven else 3))

    def test_the_same_with_the_added_shares_price_unknown_is_the_old_close(self):
        self.test_a_raised_stop_filling_the_users_shares_too_is_not_an_overfill(proven=False)
        self.assertIn('[also closed 50 of your own shares]', self.row(self.rows()[0]).note)
        self.assertIn('own-shares cover confirmed', self.row(self.rows()[0]).note)

    def test_an_over_raise_follows_the_holding_not_the_apps_part(self):
        o = self.open_app_long(qty=3, stop=95.0, target=110.0)
        self.fy.manual(X, BUY, 50, 100.0)
        self._raise(o, 60)                                                   # 53 held, legs raised to 60
        seen = []
        for _ in range(4):
            self._slow(); seen.append(self._working(X, (3, 4)))
        self.assertTrue(all(q == 53 for q in seen[1:]), seen)               # cut to what is held, never back to 3
        for _ in range(4):
            self.sync()
        self.assertEqual(self._working(X, (3, 4)), 53)
        self.assertEqual(self.fy.net(X), 53)


class OneBookOnlyForLiveUsersTest(OneBookTest):
    """Whole-diff review: a paper or practice-sim user's engine pass (e.g. a live row closed earlier today keeps them in
    the active set) must never adopt or trade their real FYERS positions - nor may any user's, outside market hours."""

    def _closed_live_row_and_manual_long(self):
        from server.models import Order
        r = Order(user_id=self.user.id, symbol='Y', side='LONG', qty=1, entry=100, fill_price=100, status='closed',
                  mode='live', sim=0, source='auto', broker_order_id='999', exit_price=100,
                  closed_at=datetime.utcnow() - timedelta(minutes=30), created_at=datetime.utcnow() - timedelta(hours=1))
        self.db.add(r); self.db.commit()                                     # a live row closed earlier today
        self.fy.manual(X, BUY, 10, 100.0)                                    # the user's own FYERS position
        return r

    def _passes(self, r, n=4):
        for _ in range(n):
            bo._PNL_CACHE.clear()                                            # a fresh positions snapshot each pass
            oe._sync_live(self.db, self.user, [r]); self.db.commit()

    def _orders_for(self, sym):
        return [x for x in self.fy.orders.values() if x['symbol'] == sym and x['side'] == SELL]

    def test_paper_user_positions_are_never_adopted(self):
        r = self._closed_live_row_and_manual_long()
        self.user.trading_mode = 'paper'; self.db.commit()
        self._passes(r)
        self.assertEqual(self.fyers_rows('X'), [])
        self.assertEqual(self._orders_for(X), [])

    def test_sim_user_positions_are_never_adopted(self):
        r = self._closed_live_row_and_manual_long()
        self.user.sim_enabled = 1; self.db.commit()
        self._passes(r)
        self.assertEqual(self.fyers_rows('X'), [])
        self.assertEqual(self._orders_for(X), [])

    def test_nothing_is_adopted_outside_market_hours(self):
        r = self._closed_live_row_and_manual_long()
        with patch.object(oe, '_book_hours', return_value=False):
            self._passes(r)
        self.assertEqual(self.fyers_rows('X'), [])
        self.assertEqual(self._orders_for(X), [])

    def test_a_live_user_in_market_hours_still_is(self):
        r = self._closed_live_row_and_manual_long()
        self._passes(r)
        self.assertEqual(len(self.fyers_rows('X')), 1)


class TwoLoginsOneAccountTest(OneBookTest):
    def test_another_platform_users_trade_on_the_same_account_is_never_adopted(self):
        from server.models import Order, User
        other = User(email='o@x', name='O', trading_mode='live', household_id=2)
        self.db.add(other); self.db.commit()
        theirs = Order(user_id=other.id, symbol='X', side='LONG', qty=10, entry=100, fill_price=100, status='open',
                       mode='live', sim=0, source='auto', broker_order_id='777', created_at=datetime.utcnow())
        self.db.add(theirs); self.db.commit()
        oid = self.fy.manual(X, BUY, 10, 100.0)
        self.fy.orders[str(oid)]['orderTag'] = f'1:rr{theirs.id}'              # the other login's app order
        mine = Order(user_id=self.user.id, symbol='Y', side='LONG', qty=1, entry=100, fill_price=100, status='closed',
                     mode='live', sim=0, source='auto', broker_order_id='999', exit_price=100,
                     closed_at=datetime.utcnow() - timedelta(minutes=30), created_at=datetime.utcnow() - timedelta(hours=1))
        self.db.add(mine); self.db.commit()
        for _ in range(4):
            bo._PNL_CACHE.clear()
            oe._sync_live(self.db, self.user, [mine]); self.db.commit()
        self.assertEqual([r for r in self.fyers_rows('X') if r.user_id == self.user.id], [])


def working_sell_stops(fy, sym):
    return sum(o['qty'] - o['filledQty'] for o in fy.orders.values()
               if o['symbol'] == sym and o['side'] == SELL and o['status'] == WORKING and o['type'] in (3, 4))


class FreshReviewOneTest(OneBookTest):
    """Fresh review (2026-12-16 evening): exit baseline across attempts, leg sizes after a restart, no stop on a flat
    account, the trade book read once per filled leg."""

    def test_1_a_failed_exit_does_not_leave_a_stale_baseline_for_the_next_close(self):
        o = self.open_app_long(qty=100, stop=95.0)
        oe._exit_live(self.db, self.user, 'A', 'T', self.row(o), 'manual'); self.db.commit()
        self.sync()
        [x1] = self.fy.by_tag(f'rr{o.id}x1'); self.fy.reject_later(x1['id'])
        self.passes(3)
        self.fy.manual(X, SELL, 40, 100.0)                                   # the user sells 40 by hand
        self.passes(4)
        r = self.row(o)
        self.assertEqual((oe._remaining(r), self.fy.net(X)), (60, 60))
        oe._exit_live(self.db, self.user, 'A', 'T', r, 'manual'); self.db.commit()
        self.passes(2)
        second = [t['qty'] for t in self.fy.orders.values() if t['orderTag'].startswith(f'1:rr{o.id}x')
                  and t['orderTag'] != f'1:rr{o.id}x1']
        self.assertEqual(second, [60])                                       # all that is held, not 20

    def _two_user_stops(self, restart):
        o = self.open_app_long(qty=50, stop=95.0)
        self.fy.manual_order(X, SELL, 10, type=4, stop=94.0, limit=93.0)
        self.passes(3)
        if restart:
            bo.OWN_LEG_QTY.clear(); oe._HELD_RAISE.clear()                  # a new engine process
        self.fy.manual_order(X, SELL, 10, type=4, stop=94.0, limit=93.0)
        self.passes(4)
        return self.row(o)

    def test_2_after_a_restart_our_own_resized_stop_is_not_taken_for_a_user_raise(self):
        r = self._two_user_stops(restart=True)
        self.assertEqual(self.fy.orders[r.stop_order_id]['qty'], 30)
        self.assertLessEqual(working_sell_stops(self.fy, X), self.fy.net(X))

    def test_2_without_a_restart_too(self):
        r = self._two_user_stops(restart=False)
        self.assertEqual(self.fy.orders[r.stop_order_id]['qty'], 30)
        self.assertLessEqual(working_sell_stops(self.fy, X), self.fy.net(X))

    def test_3_no_stop_is_placed_on_an_account_the_user_has_made_flat(self):
        o = self.open_app_long(qty=10, stop=95.0)
        sid = self.row(o).stop_order_id
        self.fy.orders[sid]['status'] = CANCELLED                            # the user cancels the app's stop...
        self.fy.manual(X, SELL, 10, 99.0)                                    # ...and sells the 10 by hand
        n0 = len(self.fy.orders)
        oe._sync_live(self.db, self.user, self.rows(mode='live')); self.db.commit()
        placed = [v for k, v in list(self.fy.orders.items())[n0:] if v['orderTag'] != '2:Untagged']
        self.assertEqual(placed, [])
        self.assertEqual(self.fy.working(), [])

    def test_3_place_protective_legs_places_nothing_for_a_zero_quantity(self):
        o = self.open_app_long(qty=10, stop=95.0)
        r = self.row(o)
        r.stop_order_id = None; self.db.commit()
        n0 = self.fy.place_calls
        oe._place_protective_legs('A', 'T', r, {}, qty=0)
        self.assertEqual(self.fy.place_calls, n0)

    def test_4_a_filled_leg_on_an_open_row_is_priced_from_the_trade_book_once(self):
        ids = self.adopt_with_targets()
        before = self.fy.tradebook_calls
        self.passes(4)
        self.assertLessEqual(self.fy.tradebook_calls - before, 1)

    def adopt_with_targets(self):
        # an app row whose own target has filled while a user's limit for other shares keeps the row open
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        self.fy.manual(X, BUY, 20, 100.0)
        self.passes(4); self.age_rows()
        r = self.row(o)
        self.fy.fill(r.target_order_id, 110.0, qty=self.fy.orders[r.target_order_id]['qty'] - 1)
        self.fy.orders[r.target_order_id]['status'] = 2                      # fully done at the broker
        self.passes(1)
        return o


class PerUserTwoWaySyncTest(OneBookTest):
    """Two-way sync is a PER-USER setting (My settings, `fyers_one_book`), defaulting to config.json."""

    def setUp(self):
        super().setUp()
        for p in list(self._patches):                       # use the REAL per-user resolution, not the blanket patch
            if getattr(p, 'attribute', None) == '_one_book':
                p.stop(); self._patches.remove(p)
        oe._BOOK_FLAG.clear()

    def set_mine(self, user, on):
        from server.models import Settings
        self.db.expire_all()
        s = self.db.query(Settings).filter_by(user_id=user.id).first()
        if s is None:
            s = Settings(user_id=user.id, data={}); self.db.add(s)
        s.data = {**(s.data or {}), 'fyers_one_book': on}
        self.db.commit(); self.db.expire_all()
        oe._BOOK_FLAG.clear()

    def book_passes(self, user, n=3):
        for _ in range(n):
            bo._PNL_CACHE.clear()
            rows = [o for o in self.db.query(Order).filter_by(user_id=user.id, mode='live').all()
                    if o.status in ('pending', 'open')]
            oe._sync_live(self.db, user, rows); self.db.commit()

    def test_off_for_one_user_and_on_for_another(self):
        u2 = User(email='u2@x', name='U2', trading_mode='live', household_id=1)
        self.db.add(u2); self.db.commit()
        fy2 = FakeFyers(ltp=100.0); fy2.auto_fill_market = False
        fys = {'A': self.fy, 'B': fy2}
        self.set_mine(self.user, False); self.set_mine(u2, True)
        self.fy.manual(Y, BUY, 20, 100.0); fy2.manual(Y, BUY, 20, 100.0)
        with patch.object(bo, '_model', side_effect=lambda app, tok: fys[app]), \
             patch.object(oe.scanners, '_own_broker',
                          side_effect=lambda db, u: Mock(app_id='A' if u.id == self.user.id else 'B', token_enc=b'x')):
            self.book_passes(self.user); self.book_passes(u2)
        mine = self.db.query(Order).filter_by(user_id=self.user.id).all()
        theirs = self.db.query(Order).filter_by(user_id=u2.id, source='fyers').all()
        self.assertEqual(mine, [])
        self.assertEqual(self.fy.place_calls, 0)                             # nothing sent for the user with it off
        self.assertEqual(len(theirs), 1)
        self.assertEqual(len(fy2.by_tag(f'rr{theirs[0].id}s')), 1)            # adopted and given a stop
        self.assertEqual(bo.manual_working(self.user.id), [])

    def test_turned_off_mid_day_an_adopted_row_stays_protected_and_is_squared_off(self):
        from radar.utils import now_ist
        self.set_mine(self.user, True)
        self.fy.manual(Y, BUY, 20, 100.0)
        self.book_passes(self.user, 3)
        [r] = self.fyers_rows('Y')
        self.assertEqual(len(self.fy.by_tag(f'rr{r.id}s')), 1)
        self.set_mine(self.user, False)                                      # off mid-day
        self.fy.manual(X, BUY, 10, 100.0)                                    # a NEW position placed in FYERS
        self.fy.orders[self.fy.by_tag(f'rr{r.id}s')[0]['id']]['status'] = CANCELLED   # its stop goes away
        self.age_rows()
        self.book_passes(self.user, 4)
        self.assertEqual(self.fyers_rows('X'), [])                           # nothing new is adopted
        legs = [l for l in self.fy.by_tag(f'rr{r.id}s') if l['status'] == WORKING]
        self.assertEqual([l['qty'] for l in legs], [20])                     # the adopted row is still protected
        at = now_ist().replace(hour=15, minute=25)
        with patch('radar.utils.now_ist', return_value=at), patch.object(oe.scanners, 'radar_state', return_value={}):
            oe._square_off_live(self.db); self.db.commit()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{r.id}x1')], [20])   # ...and squared off

    def test_turned_on_mid_day_adoption_starts_on_the_next_passes(self):
        self.set_mine(self.user, False)
        self.fy.manual(Y, BUY, 20, 100.0)
        self.book_passes(self.user, 3)
        self.assertEqual(self.fyers_rows(), [])
        self.set_mine(self.user, True)
        self.book_passes(self.user, 3)
        self.assertEqual(len(self.fyers_rows('Y')), 1)

    def test_the_config_default_applies_when_the_user_never_saved_it(self):
        import radar.utils as ru
        real = ru.load_config
        self.fy.manual(Y, BUY, 20, 100.0)
        with patch.object(ru, 'load_config', side_effect=lambda *a, **k: {**real(*a, **k), 'fyers_one_book': False}):
            oe._BOOK_FLAG.clear(); self.book_passes(self.user, 3)
        self.assertEqual(self.fyers_rows(), [])
        with patch.object(ru, 'load_config', side_effect=lambda *a, **k: {**real(*a, **k), 'fyers_one_book': True}):
            oe._BOOK_FLAG.clear(); self.book_passes(self.user, 3)
        self.assertEqual(len(self.fyers_rows('Y')), 1)
        with patch.object(ru, 'load_config', side_effect=lambda *a, **k: {k2: v for k2, v in real(*a, **k).items()
                                                                          if k2 != 'fyers_one_book'}):
            oe._BOOK_FLAG.clear()
            self.assertFalse(oe._one_book(User(id=999)))                     # no setting anywhere: OFF

    def test_the_setting_is_a_per_user_setting_with_the_config_default(self):
        from radar.control import USER_SETTINGS, EDITABLE_CONFIG, validate_config_patch, USER_EDITABLE
        self.assertIn('fyers_one_book', USER_SETTINGS)
        self.assertEqual(EDITABLE_CONFIG['fyers_one_book'][0], 'bool')
        self.assertEqual(validate_config_patch({'fyers_one_book': False}, allowed_keys=USER_EDITABLE),
                         {'fyers_one_book': False})


class FreshThreeTest(PerUserTwoWaySyncTest):
    """Fresh review 3 (2026-12-16 night)."""

    def test_1_a_row_with_fyers_shares_merged_in_keeps_one_book_handling_when_sync_is_turned_off(self):
        from radar.utils import now_ist
        self.set_mine(self.user, True)
        o = self.open_app_long(qty=10, stop=95.0)
        self.fy.manual(X, BUY, 50, 100.0)
        mine = self.fy.manual_order(X, SELL, 50, type=4, stop=96.0, limit=95.5)
        self.book_passes(self.user, 5)
        r = self.row(o)
        self.assertEqual((r.qty, self.fy.orders[r.stop_order_id]['qty']), (60, 10))
        self.assertTrue(r.fyers_merged)
        self.set_mine(self.user, False)
        self.book_passes(self.user, 3)
        self.assertEqual(working_sell_stops(self.fy, X), 60)                 # still sized around the user's stop
        self.fy.auto_fill_market = True
        at = now_ist().replace(hour=15, minute=25)
        for _ in range(3):
            with patch('radar.utils.now_ist', return_value=at), patch.object(oe.scanners, 'radar_state', return_value={}):
                oe._square_off_live(self.db); self.db.commit()
            self.book_passes(self.user, 1)
        self.assertEqual(self.fy.net(X), 0)
        self.assertEqual(self.fy.orders[mine]['status'], CANCELLED)          # nothing left on a flat account

    def test_2_the_exit_baseline_survives_another_process_continuing_the_exit(self):
        from tests.fake_fyers import FILLED
        self.set_mine(self.user, True)
        self.seed_atr('Y')
        self.fy.manual(Y, BUY, 100, 100.0)
        ids = [self.fy.manual_order(Y, SELL, 50, type=4, stop=97.0, limit=96.5),
               self.fy.manual_order(Y, SELL, 30, type=4, stop=95.0, limit=94.5)]
        self.book_passes(self.user, 4); self.age_rows(); self.book_passes(self.user, 2)
        [r] = self.fyers_rows('Y')
        self.fy.cancel_lag_reads = 2
        real = self.fy.cancel_order
        def cancel(data):
            if str(data.get('id')) == ids[0]:
                self.fy.fill(ids[0], 97.0)
                return {'s': 'error', 'code': -51, 'message': 'order not cancellable'}
            return real(data)
        self.fy.cancel_order = cancel
        self.fy.auto_fill_market = True
        oe._exit_live(self.db, self.user, 'A', 'T', self.row(r), 'manual'); self.db.commit()   # the web pod
        if hasattr(oe, '_EXIT_USER_BASE'):
            oe._EXIT_USER_BASE.clear()                                       # the engine pod's memory is empty
        real_fp = bo.fetch_positions
        n = {'k': 0}
        def fp(*a, **k):
            n['k'] += 1
            return {'Y': {'net_qty': 100, 'last_price': 100.0}} if n['k'] <= 1 else real_fp(*a, **k)
        with patch.object(bo, 'fetch_positions', side_effect=fp):
            self.book_passes(self.user, 3)
        self.assertEqual(self.fy.net(Y), 0)                                  # never a reverse short

    def test_3_after_a_restart_an_unknown_leg_size_is_left_alone_while_the_holding_is_unknown(self):
        self.set_mine(self.user, True)
        o = self.open_app_long(qty=3, stop=95.0, target=110.0)
        r = self.row(o)
        self.fy.manual(X, BUY, 50, 100.0)
        self.fy.orders[r.stop_order_id]['qty'] = 53                          # the user raised it to cover their 50
        bo.OWN_LEG_QTY.clear(); oe._HELD_RAISE.clear()                       # a restart
        real_fp = bo.fetch_positions
        with patch.object(bo, 'fetch_positions', side_effect=bo.OrderError('down')):
            self.book_passes(self.user, 1)                                   # first positions read fails
        seen = [self.fy.orders[r.stop_order_id]['qty']]
        for _ in range(4):
            self.book_passes(self.user, 1); seen.append(self.fy.orders[r.stop_order_id]['qty'])
        self.assertEqual(seen, [53] * 5)                                     # never cut to 3 under the user's 50
        self.assertIsNotNone(real_fp)

    def test_4_another_users_fill_is_never_merged_into_this_users_row(self):
        u2 = User(email='u2@x', name='U2', trading_mode='live', household_id=1)
        self.db.add(u2); self.db.commit()
        self.set_mine(self.user, True)
        o = self.open_app_long(qty=10, stop=95.0)
        theirs = Order(user_id=u2.id, symbol='X', side='LONG', qty=20, entry=100.0, status='open', mode='live',
                       source='auto', broker_order_id='x')
        self.db.add(theirs); self.db.commit()
        oid = self.fy.place_order({'symbol': X, 'qty': 20, 'type': 2, 'side': BUY, 'productType': 'INTRADAY',
                                   'orderTag': f'rr{theirs.id}'})['id']
        self.fy.fill(oid, 100.0)
        self.book_passes(self.user, 5)
        self.assertEqual(self.row(o).qty, 10)

    def test_5_a_config_mid_write_does_not_turn_two_way_sync_off(self):
        import radar.utils as ru
        real = ru.load_config
        oe._BOOK_FLAG.clear()
        self.assertTrue(oe._one_book(User(id=998)))                          # config.json: on
        oe._BOOK_FLAG.clear()
        with patch.object(ru, 'load_config', side_effect=ValueError('half-written')):
            self.assertTrue(oe._one_book(User(id=998)))                      # last good value kept
        calls = {'n': 0}
        def counting(*a, **k):
            calls['n'] += 1
            return real(*a, **k)
        oe._BOOK_FLAG.clear()
        with patch.object(ru, 'load_config', side_effect=counting):
            for _ in range(5):
                oe._one_book(User(id=997))
        self.assertEqual(calls['n'], 1)                                      # config read on a cache miss only



class FreshFiveTest(OneBookTest):
    """Fresh review 5: the exit baseline lives on the ROW (every pod, every attempt of the same exit); a settings read
    failure never caches a guess; an unknown-size leg is left alone only briefly."""
    adopt = ReviewThirteenTest.adopt

    def two_pods(self):
        """Run with SEPARATE per-process memories, as on the web pod and the engine pod (if any memory exists)."""
        return [patch.object(oe, '_EXIT_USER_BASE', {}, create=True) for _ in range(2)]

    def test_1_a_pods_old_memory_never_shortens_a_later_close(self):
        o = self.open_app_long(qty=100, stop=95.0)
        web, engine = self.two_pods()
        with web:
            oe._exit_live(self.db, self.user, 'A', 'T', self.row(o), 'manual'); self.db.commit()
            web_mem = getattr(oe, '_EXIT_USER_BASE', {})
        with engine:
            self.sync()
            [x1] = self.fy.by_tag(f'rr{o.id}x1'); self.fy.reject_later(x1['id'])
            self.passes(3)
            self.fy.manual(X, SELL, 40, 100.0)
            self.passes(4)
        r = self.row(o)
        self.assertEqual((oe._remaining(r), self.fy.net(X)), (60, 60))
        with patch.object(oe, '_EXIT_USER_BASE', web_mem, create=True):     # the web pod again, its old memory
            oe._exit_live(self.db, self.user, 'A', 'T', r, 'manual'); self.db.commit()
        with engine:
            self.passes(2)
        second = [t['qty'] for t in self.fy.orders.values() if t['orderTag'].startswith(f'1:rr{o.id}x')
                  and t['orderTag'] != f'1:rr{o.id}x1']
        self.assertEqual(second, [60])

    def test_2_the_baseline_survives_the_send_claim_and_a_lost_reply(self):
        ids = self.adopt(100, orders=[(50, dict(type=4, stop=97.0, limit=96.5)), (30, dict(type=4, stop=95.0, limit=94.5))])
        [r] = self.fyers_rows('Y')
        real = self.fy.cancel_order
        def cancel(data):
            if str(data.get('id')) == ids[0]:
                self.fy.fill(ids[0], 97.0)
                return {'s': 'error', 'code': -51, 'message': 'order not cancellable'}
            return real(data)
        self.fy.cancel_order = cancel
        self.fy.auto_fill_market = True
        web, engine = self.two_pods()
        with web, patch.object(bo, 'square_off_live', side_effect=bo.BrokerUncertain('timeout')):
            oe._exit_live(self.db, self.user, 'A', 'T', self.row(r), 'manual'); self.db.commit()
        r = self.row(r)
        r.exit_sent_at = datetime.utcnow() - timedelta(seconds=200); self.db.commit()   # past the grace
        real_fp = bo.fetch_positions
        n = {'k': 0}
        def fp(*a, **k):
            n['k'] += 1
            return {'Y': {'net_qty': 100, 'last_price': 100.0}} if n['k'] <= 2 else real_fp(*a, **k)
        with engine, patch.object(bo, 'fetch_positions', side_effect=fp):
            self.passes(3)
        self.assertEqual(self.fy.net(Y), 0)                                  # 50 sent, not 100

    def test_3_a_settings_read_failure_is_never_cached_and_fails_safe(self):
        import radar.control as rc
        for p in list(self._patches):
            if getattr(p, 'attribute', None) == '_one_book':
                p.stop(); self._patches.remove(p)
        oe._BOOK_FLAG.clear()
        u = User(id=4242)
        with patch.object(rc, 'user_settings', side_effect=RuntimeError('db hiccup')):
            self.assertFalse(oe._one_book(u))                                # nothing known: OFF
        self.assertNotIn(4242, oe._BOOK_FLAG)                                # and not cached
        self.assertTrue(oe._one_book(u))                                     # read fine: config.json says on
        oe._BOOK_FLAG[4242] = ((True, 'stop'), -1e9)                         # expired, but last known ON
        with patch.object(rc, 'user_settings', side_effect=RuntimeError('db hiccup')):
            self.assertTrue(oe._one_book(u))                                 # the last value read for this user

    def _restarted_raise(self, user_stop=False):
        o = self.open_app_long(qty=3, stop=95.0, target=110.0)
        r = self.row(o)
        self.fy.manual(X, BUY, 50, 100.0)
        self.fy.orders[r.stop_order_id]['qty'] = 53
        bo.OWN_LEG_QTY.clear(); oe._HELD_RAISE.clear()
        if user_stop:
            self.fy.manual_order(X, SELL, 2, type=4, stop=96.0, limit=95.5)     # the user's own stop for 2 (cover)
        seen = []
        with patch.object(bo, 'fetch_positions', side_effect=bo.OrderError('down')):
            for _ in range(9):
                self.sync(); seen.append(self.fy.orders[r.stop_order_id]['qty'])
        return seen

    def test_4_an_unknown_size_is_left_alone_only_for_a_few_passes(self):
        seen = self._restarted_raise()
        self.assertEqual(seen[:6], [53] * 6)
        self.assertEqual(seen[-1], 3)                                        # then the row's own size
        self.assertEqual(sum('could not be confirmed' in str(c) for c in self.alerts.call_args_list), 1)

    def test_4_never_left_alone_when_the_user_has_their_own_stop_for_it(self):
        seen = self._restarted_raise(user_stop=True)
        self.assertEqual(seen[0], 1)                                         # 3 held by the row - the user's 2


class FreshSixTest(OneBookTest):
    """Fresh review 6: the exit is capped by the user's exit fills NOT YET ABSORBED into the row - a persisted per-row
    counter (orders.user_fills_absorbed), not a baseline taken when the exit starts."""
    adopt = ReviewThirteenTest.adopt
    square_off = ReviewThirteenTest.square_off

    def test_p1_a_second_square_off_after_the_user_sold_everything_sends_nothing(self):
        from tests.fake_fyers import FILLED
        ids = self.adopt(100, orders=[(50, dict(type=4, stop=97.0, limit=96.5)), (50, dict(type=4, stop=95.0, limit=94.5))])
        [r] = self.fyers_rows('Y')
        real = self.fy.cancel_order
        def cancel(data):
            i = str(data.get('id'))
            if i in ids and self.fy.orders[i]['status'] != FILLED:
                self.fy.fill(i, 97.0)
                return {'s': 'error', 'code': -51, 'message': 'not cancellable'}
            return real(data)
        self.fy.cancel_order = cancel
        self.fy.auto_fill_market = True
        with patch.object(bo, 'fetch_positions', return_value={'Y': {'net_qty': 100, 'last_price': 100.0}}):
            self.square_off()
            self.square_off()                                                # re-claimed by the next pass
        self.assertEqual(self.fy.by_tag(f'rr{r.id}x1'), [])
        self.assertEqual(self.fy.net(Y), 0)

    def test_p2_a_user_fill_just_before_the_exit_is_not_sold_again(self):
        ids = self.adopt(100, orders=[(50, dict(type=1, limit=105.0)), (50, dict(type=1, limit=110.0))])
        [r] = self.fyers_rows('Y')
        self.fy.fill(ids[0], 105.0)                                          # the user's own target sold 50
        self.fy.auto_fill_market = True
        with patch.object(bo, 'fetch_positions', return_value={'Y': {'net_qty': 100, 'last_price': 105.0}}):
            self.square_off()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{r.id}x1')], [50])
        self.assertEqual(self.fy.net(Y), 0)

    def test_a_booked_manual_part_close_is_absorbed_and_never_subtracted_again(self):
        o = self.open_app_long(qty=100, stop=95.0)
        self.fy.manual(X, SELL, 40, 100.0)                                   # booked as a manual part-close
        self.passes(4)
        r = self.row(o)
        self.assertEqual((oe._remaining(r), r.user_fills_absorbed), (60, 40))
        self.fy.auto_fill_market = True
        self.square_off()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{o.id}x1')], [60])   # all 60, not 20
        self.assertEqual(self.fy.net(X), 0)

    def test_an_adopted_user_stop_that_filled_part_is_counted_once(self):
        self.seed_atr('Y')
        self.fy.manual(Y, BUY, 100, 100.0)
        sl = self.fy.manual_order(Y, SELL, 100, type=4, stop=97.0, limit=96.5)   # adopted as the row's stop
        self.passes(4); self.age_rows(); self.passes(2)
        [r] = self.fyers_rows('Y')
        self.assertEqual(r.stop_order_id, sl)
        self.fy.fill(sl, 97.0, qty=30)                                       # part of it executed
        self.fy.auto_fill_market = True
        with patch.object(bo, 'fetch_positions', return_value={'Y': {'net_qty': 100, 'last_price': 97.0}}):
            self.square_off()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{r.id}x1')], [70])   # booked 30 + exit 70, once
        self.assertEqual(self.fy.net(Y), 0)

    def test_a_row_from_before_this_deploy_initialises_safely(self):
        o = self.open_app_long(qty=100, stop=95.0)
        self.fy.manual_order(X, SELL, 10, type=1, limit=150.0)               # an unrelated user limit (not filled)
        self.db.query(Order).filter_by(id=o.id).update({'user_fills_absorbed': None}); self.db.commit()
        self.passes(1)
        self.assertEqual(self.row(o).user_fills_absorbed, 0)
        self.fy.auto_fill_market = True
        self.square_off()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{o.id}x1')], [100])

    def test_the_opposite_stop_rule_is_a_per_user_setting(self):
        from radar.control import USER_SETTINGS, EDITABLE_CONFIG, validate_config_patch, USER_EDITABLE, ControlError
        from server.models import Settings
        self.assertIn('fyers_opposite_stop_rule', USER_SETTINGS)
        self.assertEqual(EDITABLE_CONFIG['fyers_opposite_stop_rule'][:2], ('choice', ('stop', 'entry')))
        with self.assertRaises(ControlError):
            validate_config_patch({'fyers_opposite_stop_rule': 'maybe'}, allowed_keys=USER_EDITABLE)
        self.db.add(Settings(user_id=self.user.id, data={'fyers_opposite_stop_rule': 'entry'})); self.db.commit()
        oe._BOOK_FLAG.clear()
        self.assertEqual(oe._opposite_stop_rule(self.user), 'entry')
        self.assertEqual(oe._opposite_stop_rule(User(id=777)), 'stop')       # default from config.json


class FreshSevenTest(OneBookTest):
    """Fresh review 7: the absorbed counter is written correctly (increments accumulate, fresh legs, only fills not yet
    counted) - and a safety net makes sure a wrong count can never leave shares at the broker."""
    adopt = ReviewThirteenTest.adopt
    square_off = ReviewThirteenTest.square_off

    def setUp(self):
        super().setUp()
        self.clock = [1000.0]

    def squares(self, n=4, age_mismatch=False):
        """The square-off runs every pass after the cutoff, as in the engine: a pass every 5 s (a fake clock). With
        age_mismatch, enough passes run for the safety net's back-to-back confirmation window."""
        n = max(n, 6) if age_mismatch else n
        with patch.object(oe, '_mono', side_effect=lambda: self.clock[0]):
            for _ in range(n):
                self.clock[0] += 5.0
                self.square_off(); self.sync()

    def test_1_increments_from_two_detached_user_legs_both_count(self):
        ids = self.adopt(100, orders=[(100, dict(type=4, stop=97.0, limit=96.5)), (100, dict(type=1, limit=110.0))])
        [r] = self.fyers_rows('Y')
        self.assertEqual((r.stop_order_id, r.target_order_id), tuple(ids))
        self.fy.fill(ids[0], 97.0, qty=20); self.fy.fill(ids[1], 110.0, qty=30)
        for i in ids:
            self.fy.orders[i]['status'] = CANCELLED
        self.sync()
        r = self.row(r)
        self.assertEqual((oe._remaining(r), r.user_fills_absorbed), (50, 50))
        self.fy.auto_fill_market = True
        self.squares()
        self.assertEqual(self.fy.net(Y), 0)
        self.assertFalse([c for c in self.alerts.call_args_list if 'did not match' in str(c)])

    def test_2_a_merge_in_the_same_pass_as_a_leg_drop_counts_with_fresh_legs(self):
        ids = self.adopt(100, orders=[(100, dict(type=4, stop=97.0, limit=96.5))])
        [r] = self.fyers_rows('Y')
        self.fy.manual(Y, BUY, 50, 100.0)
        self.sync()
        self.fy.fill(ids[0], 97.0, qty=20)
        self.fy.orders[ids[0]]['status'] = CANCELLED
        self.sync()
        self.passes(2)
        self.fy.auto_fill_market = True
        self.squares()
        self.assertEqual(self.fy.net(Y), 0)
        self.assertFalse([c for c in self.alerts.call_args_list if 'did not match' in str(c)])

    def test_3_a_booked_part_close_is_absorbed_only_once_even_after_a_first_sight_count(self):
        flag = {'on': False}
        for p in list(self._patches):
            if getattr(p, 'attribute', None) == '_one_book':
                p.stop(); self._patches.remove(p)
        p = patch.object(oe, '_one_book', side_effect=lambda *a, **k: flag['on']); p.start(); self._patches.append(p)
        o = self.open_app_long(qty=10)
        self.fy.manual(X, SELL, 4, 102.0)
        self.sync()
        flag['on'] = True; oe._BOOK_FLAG.clear()
        self.sync()
        r = self.row(o)
        self.assertEqual((oe._remaining(r), r.user_fills_absorbed), (6, 4))   # 4, not 8
        self.fy.manual(X, SELL, 3, 101.0)
        self.fy.auto_fill_market = True
        with patch.object(bo, 'fetch_positions', return_value={'X': {'net_qty': 6, 'last_price': 100.0}}):
            self.square_off()
        self.passes(2)
        self.assertGreaterEqual(self.fy.net(X), 0)                           # never a reverse short

    def test_4_the_safety_net_closes_what_a_wrong_count_would_leave_at_the_broker(self):
        o = self.open_app_long(qty=100, stop=95.0)
        self.fy.manual(X, SELL, 40, 100.0)
        self.passes(4)
        r = self.row(o)
        self.assertEqual((oe._remaining(r), r.user_fills_absorbed), (60, 40))
        self.db.query(Order).filter_by(id=o.id).update({'user_fills_absorbed': 0}); self.db.commit()   # a wrong count
        self.fy.auto_fill_market = True
        self.squares(2)                                                      # capped to 20: 40 would be left...
        self.assertEqual(self.fy.net(X), 40)
        self.squares(2, age_mismatch=True)                                   # ...confirmed on later reads: closed
        self.assertEqual(self.fy.net(X), 0)
        self.assertEqual(self.row(o).status, 'closed')
        self.assertEqual(sum('did not match' in str(c) for c in self.alerts.call_args_list), 1)

    def test_4_two_quick_stale_reads_never_trigger_the_safety_net(self):
        from tests.fake_fyers import FILLED
        ids = self.adopt(100, orders=[(50, dict(type=4, stop=97.0, limit=96.5)), (50, dict(type=4, stop=95.0, limit=94.5))])
        [r] = self.fyers_rows('Y')
        real = self.fy.cancel_order
        def cancel(data):
            i = str(data.get('id'))
            if i in ids and self.fy.orders[i]['status'] != FILLED:
                self.fy.fill(i, 97.0)
                return {'s': 'error', 'code': -51, 'message': 'not cancellable'}
            return real(data)
        self.fy.cancel_order = cancel
        self.fy.auto_fill_market = True
        with patch.object(bo, 'fetch_positions', return_value={'Y': {'net_qty': 100, 'last_price': 100.0}}):
            for _ in range(3):
                self.square_off()
        self.assertEqual(self.fy.net(Y), 0)                                  # the stale 100 was never sold



class FreshEightTest(OneBookTest):
    """Fresh review 8: the net needs BACK-TO-BACK sightings and an ORDER-BOOK veto; re-claims are paced."""
    adopt = ReviewThirteenTest.adopt
    square_off = ReviewThirteenTest.square_off
    squares = FreshSevenTest.squares

    def setUp(self):
        super().setUp()
        self.clock = [1000.0]

    def stale(self, n):
        return patch.object(bo, 'fetch_positions', return_value={'X': {'net_qty': n, 'last_price': 100.0}})

    def test_A_positions_lagging_for_long_never_sell_the_users_own_sale(self):
        o = self.open_app_long(qty=100, stop=95.0)
        self.fy.manual(X, SELL, 100, 100.0)                                  # the user closes all by hand
        self.fy.auto_fill_market = True
        with self.stale(100):                                                # positions keep showing 100
            self.squares(8)
        self.assertEqual(self.fy.net(X), 0)                                  # the book's -100 vetoes the net

    def test_B_an_old_sighting_never_lets_one_stale_read_fire(self):
        o = self.open_app_long(qty=100, stop=95.0)
        self.fy.manual(X, SELL, 40, 100.0)
        self.fy.auto_fill_market = True
        self.fy.fail_next = ['reject']
        with self.stale(100), patch.object(oe, '_mono', side_effect=lambda: self.clock[0]):
            oe._exit_live(self.db, self.user, 'A', 'T', self.row(o), 'reversal'); self.db.commit()
        oe._EXIT_REFUSED.clear()
        self.passes(5)
        self.assertNotIn(o.id, oe._ABSORB_MISMATCH)                          # a refused exit leaves no sighting
        self.clock[0] += 4 * 3600
        oe._ABSORB_MISMATCH[o.id] = (self.clock[0] - 4 * 3600, self.clock[0] - 4 * 3600)   # even if one were left
        self.fy.manual(X, SELL, 60, 100.0)
        with self.stale(60):
            self.squares(1)
        self.assertEqual(self.fy.net(X), 0)

    def test_the_net_still_closes_a_sell_then_rebuy_the_count_missed(self):
        o = self.open_app_long(qty=100, stop=95.0)
        self.fy.manual(X, SELL, 100, 100.0); self.fy.manual(X, BUY, 100, 100.0)   # net unchanged: nothing merged
        self.passes(3)
        self.fy.auto_fill_market = True
        self.squares(2)
        self.assertEqual(self.fy.net(X), 100)                                # capped to 0 at first...
        self.squares(4, age_mismatch=True)
        self.assertEqual(self.fy.net(X), 0)                                  # ...both reads say 100: closed
        self.assertEqual(sum('did not match' in str(c) for c in self.alerts.call_args_list), 1)

    def test_book_held_counts_only_intraday_fills_of_both_sides_any_status(self):
        o = self.open_app_long(qty=100, stop=95.0)
        a = self.fy.manual_order(X, SELL, 30, type=1, limit=101.0); self.fy.fill(a, 101.0, qty=10)   # part-filled
        b = self.fy.manual_order(X, SELL, 20, type=1, limit=101.0); self.fy.fill(b, 101.0, qty=5)
        self.fy.orders[b]['status'] = CANCELLED                              # cancelled, keeps its 5
        self.fy.manual(X, BUY, 7, 100.0)                                     # the other side
        self.fy.manual(X, BUY, 50, 100.0, product='CNC')                     # delivery: left out
        self.fy.manual(X, SELL, 3, 100.0, product='MTF')                     # left out
        book = bo.fetch_orderbook('A', 'T')
        self.assertEqual(oe._book_held(book, self.row(o)), 100 - 10 - 5 + 7)
        self.assertIsNone(oe._book_held(book, Order(symbol='Z', side='LONG')))

    def test_rate_one_book_and_one_positions_read_per_user_per_pass_and_paced_reclaims(self):
        rows = []
        for sym in ('A1', 'A2', 'A3', 'A4', 'A5'):
            o = oe._place_auto_order(self.db, self.user, symbol=sym, side='LONG', qty=10, entry=100.0, stop=95.0,
                                     target=None, order_type='market', source='auto', margin_used=0.0, note='t',
                                     sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
            self.db.commit()
            self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
            rows.append(o)
        self.sync(); self.age_rows()
        for o in rows:                                                       # the user sells each, then rebuys
            s = f'NSE:{o.symbol}-EQ'
            self.fy.manual(s, SELL, 10, 100.0); self.fy.manual(s, BUY, 10, 100.0)
        calls = {'orderbook': 0, 'positions': 0}
        for name in calls:
            real = getattr(self.fy, name)
            def counting(*a, _r=real, _n=name, **k):
                calls[_n] += 1
                return _r(*a, **k)
            setattr(self.fy, name, counting)
        with patch.object(oe, '_mono', side_effect=lambda: self.clock[0]):
            for _ in range(12):                                              # one minute of 5 s passes
                self.clock[0] += 5.0
                self.square_off()
        per_min = calls['orderbook'] + calls['positions']
        print('\nsquare-off reads in 60 s for 5 such rows:', calls, 'total', per_min)
        # A one-book drive always sizes from a fresh order book + positions (fresh review 9), and rows with a safety-net
        # sighting in progress are re-claimed every pass: well inside FYERS's Transaction/User-info bucket (200/min;
        # our governor stops at 170/min per app).
        self.assertLessEqual(per_min, 60)


class FreshNineTest(OneBookTest):
    """Fresh review 9: the net confirms at realistic (slow) pass intervals; a one-book drive always sizes from fresh
    reads; closing every row of a stock cancels the user's own exit orders first (and a backstop after)."""
    square_off = ReviewThirteenTest.square_off

    def setUp(self):
        super().setUp()
        self.clock = [1000.0]

    def leftover_case(self, step, user_sold=False):
        """A real leftover the count missed (sell + rebuy), or - user_sold - the user's own sale the book shows."""
        o = self.open_app_long(qty=100, stop=95.0)
        if user_sold:
            self.fy.manual(X, SELL, 100, 100.0)
        else:
            self.fy.manual(X, SELL, 100, 100.0); self.fy.manual(X, BUY, 100, 100.0)
            self.passes(3)
        self.fy.auto_fill_market = True
        stale = patch.object(bo, 'fetch_positions', return_value={'X': {'net_qty': 100, 'last_price': 100.0}}) \
            if user_sold else patch.object(oe, '_book_hours', return_value=True)
        n = int(180 // step)                                                 # 15:17 -> 15:20
        with stale, patch.object(oe, '_mono', side_effect=lambda: self.clock[0]):
            for _ in range(n):
                self.clock[0] += step
                self.square_off(); self.sync()
                if self.fy.net(X) == 0:
                    break
        return self.fy.net(X)

    def test_1_the_net_fires_before_1520_at_any_realistic_pass_interval(self):
        for step in (5.0, 6.5, 8.0, 12.0, 20.0):
            with self.subTest(step=step):
                self.tearDown(); self.setUp()
                self.assertEqual(self.leftover_case(step), 0)

    def test_1_and_never_sells_the_users_own_sale_whatever_the_interval(self):
        for step in (5.0, 6.5, 8.0, 12.0, 20.0):
            with self.subTest(step=step):
                self.tearDown(); self.setUp()
                self.assertEqual(self.leftover_case(step, user_sold=True), 0)  # the user's 100 sold; never -100

    def test_2_a_user_sale_after_the_shared_snapshot_never_oversells(self):
        a = self.open_app_long(sym='Y', qty=10, stop=95.0)
        p = self.open_app_long(sym='X', qty=10, stop=95.0)
        r = self.row(p)
        self.fy.orders[r.stop_order_id]['status'] = CANCELLED
        r.stop_order_id = None; self.db.commit()
        self.fy.auto_fill_market = True
        real = self.fy.positions
        done = {'n': 0}
        def positions():
            out = real()
            done['n'] += 1
            if done['n'] == 1:
                self.fy.manual(X, SELL, 10, 100.0)                           # right after the pass's shared reads
            return out
        self.fy.positions = positions
        self.square_off()
        self.assertGreaterEqual(self.fy.net(X), 0)

    def test_3_closing_every_row_of_a_stock_cancels_the_users_own_stop_first(self):
        a = self.open_app_long(sym='X', qty=10, stop=95.0)
        b = self.open_app_long(sym='X', qty=10, stop=95.0)
        u = self.fy.manual_order(X, SELL, 5, type=4, stop=97.0, limit=96.5)
        self.passes(2)
        self.fy.auto_fill_market = True
        for _ in range(4):
            self.square_off(); self.sync()
        self.assertEqual(self.fy.net(X), 0)
        self.assertEqual(self.fy.orders[u]['status'], CANCELLED)
        self.assertFalse([w for w in self.fy.working() if w['symbol'] == X])

    def test_3_a_manual_close_of_one_of_two_rows_leaves_the_users_stop_alone(self):
        a = self.open_app_long(sym='X', qty=10, stop=95.0)
        b = self.open_app_long(sym='X', qty=10, stop=95.0)
        u = self.fy.manual_order(X, SELL, 5, type=4, stop=97.0, limit=96.5)
        self.passes(2)
        self.fy.auto_fill_market = True
        oe._exit_live(self.db, self.user, 'A', 'T', self.row(a), 'manual'); self.db.commit()
        self.passes(3)
        self.assertEqual(self.fy.orders[u]['status'], WORKING)               # row b still holds 10

    def test_3_backstop_cancels_a_users_exit_order_left_on_a_flat_stock(self):
        a = self.open_app_long(sym='X', qty=10, stop=95.0)
        b = self.open_app_long(sym='X', qty=10, stop=95.0)
        self.passes(1)
        self.fy.hide_new_for_reads = 6                                       # FYERS lists the user's new stop late
        u = self.fy.manual_order(X, SELL, 5, type=4, stop=97.0, limit=96.5)
        from radar.utils import now_ist
        # placed a minute before the square-off time this test patches in (15:25), whatever the wall clock says
        self.fy.orders[u]['orderDateTime'] = now_ist().replace(hour=15, minute=24, second=0).strftime('%d-%b-%Y %H:%M:%S')
        self.fy.hide_new_for_reads = 0
        self.fy._hidden[u] = 6
        self.fy.auto_fill_market = True
        for _ in range(3):
            self.square_off(); self.sync()
        self.assertEqual([r.status for r in self.rows(mode='live')], ['closed', 'closed'])
        for _ in range(4):                                                   # closed-row sweep passes
            bo._PNL_CACHE.clear()
            oe._sync_live(self.db, self.user, self.rows(mode='live')); self.db.commit()
        self.assertEqual(self.fy.orders[u]['status'], CANCELLED)
        self.assertEqual(self.fy.net(X), 0)
        self.assertIn('left working', ' '.join(str(c) for c in self.alerts.call_args_list))



class FreshTenTest(OneBookTest):
    """Fresh review 10: the backstop only touches orders that were working when the close-all began, once per stock per
    pass, within 2 minutes; no stop churn while the net confirms; square-off also cancels the user's pending entries."""
    square_off = ReviewThirteenTest.square_off

    def setUp(self):
        super().setUp()
        self.clock = [1000.0]

    def flatten_midday(self):
        o = self.open_app_long(sym='X', qty=10, stop=95.0)
        self.fy.auto_fill_market = True
        oe._flatten_user_live(self.db, self.user, 'daily loss limit hit'); self.db.commit()
        for _ in range(3):
            self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason, self.fy.net(X)), ('closed', 'killswitch', 0))
        return r

    def sweep(self, n):
        for _ in range(n):
            bo._PNL_CACHE.clear()
            oe._sync_live(self.db, self.user, self.rows(mode='live')); self.db.commit()

    def test_I1_new_orders_placed_after_a_close_all_are_never_cancelled(self):
        self.flatten_midday()
        self.sweep(2)
        self.fy.order_time = None                                            # these are placed NOW: after the close-all
        short_entry = self.fy.manual_order(X, SELL, 5, type=1, limit=101.0)
        breakdown = self.fy.manual_order(X, SELL, 5, type=3, stop=95.0)
        e = self.fy.manual_order(X, BUY, 5, type=1, limit=99.0)
        s = self.fy.manual_order(X, SELL, 5, type=4, stop=96.0, limit=95.5)
        self.sweep(4)
        for oid in (short_entry, breakdown, e, s):
            self.assertEqual(self.fy.orders[oid]['status'], WORKING)

    def test_I1_the_backstop_only_runs_for_two_minutes_after_the_close(self):
        r = self.flatten_midday()
        from radar.utils import now_ist
        u = self.fy.manual_order(X, SELL, 5, type=4, stop=97.0, limit=96.5)
        self.fy.orders[u]['orderDateTime'] = (now_ist() - timedelta(minutes=10)).strftime('%d-%b-%Y %H:%M:%S')
        self.db.query(Order).filter_by(id=r.id).update({'closed_at': datetime.utcnow() - timedelta(minutes=3)})
        self.db.commit()
        self.sweep(4)
        self.assertEqual(self.fy.orders[u]['status'], WORKING)

    def test_I1_respects_the_users_current_two_way_sync_setting(self):
        r = self.flatten_midday()
        from radar.utils import now_ist
        u = self.fy.manual_order(X, SELL, 5, type=4, stop=97.0, limit=96.5)
        self.fy.orders[u]['orderDateTime'] = (now_ist() - timedelta(minutes=1)).strftime('%d-%b-%Y %H:%M:%S')
        with patch.object(oe, '_one_book', return_value=False):
            self.sweep(4)
        self.assertEqual(self.fy.orders[u]['status'], WORKING)

    def test_I2_two_closed_rows_never_count_as_two_flat_passes_in_one_pass(self):
        from radar.utils import now_ist
        a = self.open_app_long(sym='X', qty=10, stop=95.0)
        b = self.open_app_long(sym='X', qty=10, stop=95.0)
        self.fy.auto_fill_market = True
        oe._flatten_user_live(self.db, self.user, 'loss'); self.db.commit()
        for _ in range(3):
            self.sync()
        u = self.fy.manual_order(X, SELL, 5, type=4, stop=97.0, limit=96.5)
        self.fy.orders[u]['orderDateTime'] = (now_ist() - timedelta(minutes=1)).strftime('%d-%b-%Y %H:%M:%S')
        self.sweep(1)
        self.assertEqual(self.fy.orders[u]['status'], WORKING)                # one pass = one flat read
        self.sweep(1)
        self.assertEqual(self.fy.orders[u]['status'], CANCELLED)              # the second pass confirms
        texts = [str(c) for c in self.alerts.call_args_list if 'left working' in str(c)]
        self.assertEqual(len(texts), 1)
        self.assertIn('5@97', texts[0])                                       # each cancelled order is listed

    def budget(self, n, step=5.0):
        rows = []
        for i in range(n):
            o = oe._place_auto_order(self.db, self.user, symbol=f'S{i}', side='LONG', qty=10, entry=100.0, stop=95.0,
                                     target=None, order_type='market', source='auto', margin_used=0.0, note='t',
                                     sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
            self.db.commit()
            self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
            rows.append(o)
        self.sync(); self.age_rows()
        for o in rows:                                                       # the count misses a sell + rebuy
            sym = f'NSE:{o.symbol}-EQ'
            self.fy.manual(sym, SELL, 10, 100.0); self.fy.manual(sym, BUY, 10, 100.0)
        self.passes(3)
        self.fy.auto_fill_market = True
        calls = {'orderbook': 0, 'positions': 0, 'place_order': 0, 'cancel_order': 0, 'modify_order': 0}
        for name in calls:
            real = getattr(self.fy, name)
            def counting(*a, _r=real, _n=name, **k):
                calls[_n] += 1
                return _r(*a, **k)
            setattr(self.fy, name, counting)
        with patch.object(oe, '_mono', side_effect=lambda: self.clock[0]):
            for _ in range(int(60 // step)):
                self.clock[0] += step
                oe._flatten_user_live(self.db, self.user, 'loss'); self.db.commit()
                self.sync()
        flat = sum(1 for o in rows if self.fy.net(f'NSE:{o.symbol}-EQ') == 0)
        return sum(calls.values()), calls, flat

    def test_M1_no_stop_churn_while_the_net_confirms_and_well_under_the_governor(self):
        for n in (5, 10, 15):
            with self.subTest(n=n):
                self.tearDown(); self.setUp()
                total, calls, flat = self.budget(n)
                print(f'\nn={n}: calls in 60 s {calls} total {total}, flat {flat}/{n}')
                self.assertEqual(flat, n)                                    # the net closed every leftover
                self.assertLess(total, 120)                                  # governor: 170/min per app

    def test_M2_square_off_cancels_the_users_pending_entry_orders_in_the_stock(self):
        o = self.open_app_long(sym='X', qty=10, stop=95.0)
        entry = self.fy.manual_order(X, BUY, 5, type=1, limit=99.0)           # the user's pending buy
        self.fy.auto_fill_market = True
        for _ in range(3):
            self.square_off(); self.sync()
        self.assertEqual(self.fy.net(X), 0)
        self.assertEqual(self.fy.orders[entry]['status'], CANCELLED)
        self.assertIn('5@99', ' '.join(str(c) for c in self.alerts.call_args_list))

    def test_M2_a_midday_loss_limit_leaves_the_users_entry_orders(self):
        o = self.open_app_long(sym='X', qty=10, stop=95.0)
        entry = self.fy.manual_order(X, BUY, 5, type=1, limit=99.0)
        self.fy.auto_fill_market = True
        oe._flatten_user_live(self.db, self.user, 'loss'); self.db.commit()
        for _ in range(3):
            self.sync()
        self.assertEqual(self.fy.orders[entry]['status'], WORKING)


class FreshElevenTest(OneBookTest):
    """Fresh review 11: several rows in ONE stock are reconciled against FYERS as a stock (shortfall allocated to the
    newest rows first); a square-off re-checks the user's orders on its fresh read; square-off is per-user safe and
    also cancels the user's pending intraday entries in stocks the platform doesn't hold."""
    square_off = ReviewThirteenTest.square_off

    def setUp(self):
        super().setUp()
        self.clock = [1000.0]

    def stop_qty(self, sym=X):
        return sum(w['qty'] - w['filledQty'] for w in self.fy.working() if w['symbol'] == sym and w['side'] == SELL
                   and w['type'] in (3, 4))

    def part_sale(self, sizes, sold):
        rows = [self.open_app_long(sym='X', qty=q, stop=95.0) for q in sizes]
        self.passes(2)
        self.fy.manual(X, SELL, sold, 100.0)
        with patch.object(oe, '_mono', side_effect=lambda: self.clock[0]):
            for _ in range(8):
                self.clock[0] += 6; self.sync()
            mid = (self.fy.net(X), self.stop_qty())
            self.fy.auto_fill_market = True
            for _ in range(10):
                self.clock[0] += 6
                self.square_off(); self.sync()
        return rows, mid

    def test_I1_two_rows_and_a_manual_sale_of_one_rows_worth(self):
        rows, (held, stops) = self.part_sale((10, 10), 10)
        self.assertEqual((held, stops), (10, 10))                            # mid-day: the stop covers what is held
        self.assertEqual(self.fy.net(X), 0)                                  # square-off: flat
        self.assertEqual([r.status for r in self.rows(mode='live')], ['closed', 'closed'])

    def test_I1_two_rows_and_a_manual_sale_of_half_a_row(self):
        rows, (held, stops) = self.part_sale((10, 10), 5)
        self.assertEqual((held, stops), (15, 15))
        self.assertEqual(self.fy.net(X), 0)

    def test_I1_three_rows_newest_first(self):
        rows, (held, stops) = self.part_sale((10, 10, 10), 15)
        self.assertEqual((held, stops), (15, 15))
        live = self.rows(mode='live')
        self.assertEqual(self.fy.net(X), 0)
        oldest, middle, newest = sorted(live, key=lambda r: r.id)
        self.assertEqual((newest.exit_reason, newest.booked_qty), ('manual', 10))       # its 10 sold: closed first
        self.assertEqual((middle.booked_qty, oldest.booked_qty or 0), (5, 0))          # then 5 of the next newest

    def test_I1_a_single_row_control(self):
        rows, (held, stops) = self.part_sale((20,), 10)
        self.assertEqual((held, stops), (10, 10))
        self.assertEqual(self.fy.net(X), 0)

    def test_M1_a_user_order_placed_after_the_shared_read_is_cancelled_before_the_exit(self):
        a = self.open_app_long(sym='Y', qty=10, stop=95.0)
        p = self.open_app_long(sym='X', qty=10, stop=95.0)
        r = self.row(p)
        self.fy.orders[r.stop_order_id]['status'] = CANCELLED
        r.stop_order_id = None; self.db.commit()
        self.fy.auto_fill_market = True
        real = self.fy.positions
        st = {'n': 0, 'u': None}
        def positions():
            out = real()
            st['n'] += 1
            if st['n'] == 1:
                st['u'] = self.fy.manual_order(X, SELL, 10, type=1, limit=101.0)
            return out
        self.fy.positions = positions
        self.square_off()
        for _ in range(4):
            self.sync()
        self.assertEqual(self.fy.net(X), 0)
        self.assertEqual(self.fy.orders[st['u']]['status'], CANCELLED)

    def test_M2_one_users_square_off_failure_never_stops_another_or_the_sim(self):
        u2 = User(email='u2@x', name='U2', trading_mode='live', household_id=1)
        self.db.add(u2); self.db.commit()
        o = self.open_app_long(sym='X', qty=10, stop=95.0)
        self.db.add(Order(user_id=u2.id, symbol='Y', side='LONG', qty=1, entry=1.0, status='open', mode='live',
                          source='auto', filled_at=datetime.utcnow())); self.db.commit()
        real = oe._live_creds
        def creds(db, user):
            if user.id == u2.id:
                raise RuntimeError('boom')
            return real(db, user)
        self.fy.auto_fill_market = True
        with patch.object(oe, '_live_creds', side_effect=creds):
            self.square_off()                                                # no exception escapes
        self.sync()
        self.assertEqual(self.fy.net(X), 0)                                  # the first user was still squared off

    def test_M3_square_off_cancels_pending_intraday_entries_in_stocks_the_platform_does_not_hold(self):
        o = self.open_app_long(sym='X', qty=10, stop=95.0)
        e1 = self.fy.manual_order(Y, BUY, 5, type=1, limit=99.0)              # an entry in a stock with no row
        e2 = self.fy.manual_order(Y, SELL, 5, type=3, stop=90.0)              # a breakdown short entry
        cnc = self.fy.manual_order(Y, BUY, 5, type=1, limit=99.0, product='CNC')
        self.fy.auto_fill_market = True
        for _ in range(3):
            self.square_off(); self.sync()
        self.assertEqual((self.fy.orders[e1]['status'], self.fy.orders[e2]['status']), (CANCELLED, CANCELLED))
        self.assertEqual(self.fy.orders[cnc]['status'], WORKING)            # delivery: never
        texts = ' '.join(str(c) for c in self.alerts.call_args_list)
        self.assertIn('5@99', texts)

    def test_M3_never_on_a_midday_loss_limit(self):
        o = self.open_app_long(sym='X', qty=10, stop=95.0)
        e1 = self.fy.manual_order(Y, BUY, 5, type=1, limit=99.0)
        self.fy.auto_fill_market = True
        oe._flatten_user_live(self.db, self.user, 'loss'); self.db.commit()
        for _ in range(3):
            self.sync()
        self.assertEqual(self.fy.orders[e1]['status'], WORKING)


class FreshTwelveTest(OneBookTest):
    """Fresh review 12: unabsorbed user sales are allocated ONCE per stock; the last row of a close-all sells what is
    left; legs of closed rows are never 'the user's sales'; manual orders refused next to an adopted position;
    square-off entry cancelling survives a restart, covers stocks with only a pending app row, and is paced."""
    square_off = ReviewThirteenTest.square_off

    def setUp(self):
        super().setUp()
        self.clock = [1000.0]

    def run_squares(self, n=10, sym=X):
        with patch.object(oe, '_mono', side_effect=lambda: self.clock[0]):
            for _ in range(n):
                self.clock[0] += 6
                self.square_off(); self.sync()
                if self.fy.net(sym) == 0 and all(r.status == 'closed' for r in self.rows(mode='live')):
                    break

    def test_I1_two_rows_and_a_sale_just_before_square_off_sell_the_rest_in_one_go(self):
        a = self.open_app_long(sym='X', qty=10, stop=95.0)
        b = self.open_app_long(sym='X', qty=10, stop=95.0)
        self.passes(2)
        self.fy.manual(X, SELL, 5, 100.0)
        self.fy.auto_fill_market = True
        self.run_squares(1)
        self.assertEqual(self.fy.net(X), 0)                                  # 10 + 5 sent in the first pass
        self.assertFalse([c for c in self.alerts.call_args_list if 'sold the rest' in str(c)])

    def test_I1_shares_added_on_top_of_two_rows_are_squared_off_too(self):
        a = self.open_app_long(sym='X', qty=10, stop=95.0)
        b = self.open_app_long(sym='X', qty=10, stop=95.0)
        self.passes(2)
        self.fy.manual(X, BUY, 5, 100.0)
        self.passes(3)
        self.fy.auto_fill_market = True
        self.run_squares(3)
        self.assertEqual(self.fy.net(X), 0)

    def test_I2_a_closed_rows_user_stop_fill_is_not_counted_as_the_users_sale_for_another_row(self):
        self.seed_atr('Y')
        self.fy.manual(Y, BUY, 20, 100.0)
        us = self.fy.manual_order(Y, SELL, 20, type=3, stop=95.0)          # adopted as the FYERS row's stop
        self.passes(4); self.age_rows(); self.passes(2)
        [f] = self.fyers_rows('Y')
        m = self.open_app_long(sym='Y', qty=10, stop=90.0)
        self.passes(2)
        self.fy.fill(us, 95.0)
        self.passes(3)
        self.assertEqual(self.row(f).status, 'closed')
        self.fy.auto_fill_market = True
        oe._exit_live(self.db, self.user, 'A', 'T', self.row(m), 'manual'); self.db.commit(); self.sync()
        self.assertEqual(self.fy.net(Y), 0)                                  # the manual Close works at once
        self.assertFalse([c for c in self.alerts.call_args_list if 'did not match' in str(c)])

    def test_I2_a_manual_order_is_refused_in_a_stock_held_outside_the_app_or_adopted(self):
        import asyncio
        from server.routers import trading
        from server.models import BrokerConnection
        self.db.add(BrokerConnection(user_id=self.user.id, broker='fyers', app_id='A', secret_enc='s', token_enc=b'x'))
        self.db.commit()
        self.fy.manual(Y, BUY, 20, 100.0)
        self.passes(3)
        self.assertEqual(len(self.fyers_rows('Y')), 1)                       # adopted
        req = Mock()
        async def body():
            return {'symbol': 'NSE:Y-EQ', 'side': 'LONG', 'qty': 5, 'entry': 100.0, 'stop': 95.0}
        req.json = body
        with patch.object(oe, '_account_gate', return_value=(False, '', False)), \
             patch.object(oe, '_price_map', return_value={}):
            r = asyncio.run(trading.place_order(req, user=self.user, db=self.db))
        self.assertEqual(r.status_code, 409)
        self.assertIn('hold this stock', r.body.decode())
        self.assertEqual(len([o for o in self.rows(mode='live') if o.source != 'fyers']), 0)

    def test_m2_after_a_restart_entries_placed_after_the_square_off_time_are_kept(self):
        from radar.utils import now_ist
        o = self.open_app_long(sym='X', qty=10, stop=95.0)
        old = self.fy.manual_order(Y, BUY, 5, type=1, limit=99.0)
        self.fy.orders[old]['orderDateTime'] = now_ist().replace(hour=14, minute=0).strftime('%d-%b-%Y %H:%M:%S')
        new = self.fy.manual_order(Y, BUY, 5, type=1, limit=98.0)
        self.fy.orders[new]['orderDateTime'] = now_ist().replace(hour=15, minute=22).strftime('%d-%b-%Y %H:%M:%S')
        oe._SQ_ENTRIES.clear()                                               # a restart after the square-off time
        self.fy.auto_fill_market = True
        self.square_off(); self.sync()
        self.assertEqual(self.fy.orders[old]['status'], CANCELLED)
        self.assertEqual(self.fy.orders[new]['status'], WORKING)

    def test_m3_a_stock_with_only_a_pending_app_row_is_treated_as_not_held(self):
        p = oe._place_auto_order(self.db, self.user, symbol='Y', side='LONG', qty=5, entry=100.0, stop=95.0,
                                 target=None, order_type='limit', source='auto', margin_used=0.0, note='t',
                                 sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        mine = self.fy.manual_order(Y, BUY, 5, type=1, limit=99.0)
        self.square_off(); self.sync()
        self.assertEqual(self.fy.orders[mine]['status'], CANCELLED)
        self.assertEqual(self.fy.by_tag(f'rr{p.id}')[0]['status'], CANCELLED)   # the app's own entry too

    def test_m4_a_user_with_nothing_open_is_checked_once_a_minute_and_not_after_all_is_done(self):
        reads = {'n': 0}
        real = self.fy.orderbook
        def counting(*a, **k):
            reads['n'] += 1
            return real(*a, **k)
        self.fy.orderbook = counting
        with patch.object(oe, '_mono', side_effect=lambda: self.clock[0]):
            for _ in range(24):                                              # 2 minutes of 5 s passes
                self.clock[0] += 5
                self.square_off()
        self.assertLessEqual(reads['n'], 2)


class FreshThirteenTest(OneBookTest):
    """Fresh review 13: the stock's last row only counts other rows whose exits are REALLY at the broker; every
    one-book exit is capped by what the order book says is held, less the other rows' unexited shares."""
    square_off = ReviewThirteenTest.square_off

    def two_rows(self):
        a = self.open_app_long(sym='X', qty=10, stop=95.0)
        b = self.open_app_long(sym='X', qty=10, stop=95.0)
        self.passes(2)
        self.fy.auto_fill_market = True
        return a, b

    def test_a_row_whose_exit_is_only_wanted_is_never_sold_by_the_last_row(self):
        a, b = self.two_rows()
        self.fy.fail_cancels = 1                                             # A's first cancel fails: A stays WANTED
        self.square_off()
        self.assertLessEqual(sum(o['qty'] for o in self.fy.orders.values() if o['side'] == SELL and o['type'] == 2
                                 and o['orderTag'].startswith(f'1:rr{b.id}x')), 10)
        ra = self.row(a)
        if ra.stop_order_id and self.fy.orders[ra.stop_order_id]['status'] == WORKING:
            self.fy.fill(ra.stop_order_id, 95.0)                             # A's stop fills before the retry
        for _ in range(3):
            self.square_off(); self.sync()
        self.assertEqual(self.fy.net(X), 0)                                  # never a reverse short

    def test_cancel_lag_and_a_lagging_positions_read_never_oversell(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                self.tearDown(); self.setUp()
                a, b = self.two_rows()
                self.fy.cancel_lag_reads = 1
                if stale:
                    real = self.fy.positions; hist = []
                    def lagging():
                        cur = real(); hist.append(cur)
                        return hist[-2] if len(hist) >= 2 else cur
                    self.fy.positions = lagging
                for _ in range(4):
                    self.square_off(); self.sync()
                self.assertEqual(self.fy.net(X), 0)
                sells = [o['qty'] for o in self.fy.orders.values() if o['side'] == SELL and o['type'] == 2]
                self.assertEqual(sorted(sells), [10, 10])                    # each row sells its own 10, once


class FreshFourteenTest(OneBookTest):
    """Fresh review 14: a lagging order book never turns our own (not yet listed) orders into a "manual part-close";
    the exit cap is skipped while the row's own entry isn't in the book yet; a flat account is no phantom manual short."""

    def book_lag(self, oid, reads):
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

    def stop_replaced_late_then_part_filled(self):
        o = self.open_app_long(qty=20, age=120)
        self.fy.orders[self.row(o).stop_order_id]['status'] = CANCELLED      # cancelled at the broker, not by us
        self.fy.hide_new_for_reads = 2                                       # the re-placed stop is listed 2 reads late
        self.sync()
        self.fy.hide_new_for_reads = 0
        s1 = self.row(o).stop_order_id
        self.fy.fill(s1, 95.0, qty=10)                                       # 10 of 20 sold by OUR stop
        for _ in range(3):
            self.sync()
        return o

    def test_I1a_an_unlisted_own_leg_is_never_booked_as_a_manual_part_close(self):
        for one_book in (True, False):
            with self.subTest(one_book=one_book):
                self.tearDown(); self.setUp()
                with patch.object(oe, '_one_book', return_value=one_book):
                    o = self.stop_replaced_late_then_part_filled()
                    r = self.row(o)
                    self.assertEqual(r.status, 'open')                       # 10 still held: never closed
                    self.assertNotIn('PART CLOSED IN FYERS', r.note or '')
                    self.assertEqual(self.fy.net(X), 10)
                    from radar.utils import now_ist
                    with patch('radar.utils.now_ist', return_value=now_ist().replace(hour=15, minute=17)), \
                         patch.object(oe.scanners, 'radar_state', return_value={}):
                        self.fy.auto_fill_market = True
                        for _ in range(3):
                            oe._square_off_live(self.db); self.db.commit(); self.sync()
                    self.assertEqual(self.fy.net(X), 0)

    def test_I1_a_siblings_unlisted_exit_is_no_manual_sale_and_no_overfill(self):
        self.fy.auto_fill_market = True
        a = self.open_app_long(qty=5)
        b = self.open_app_long(qty=10)
        self.passes(1)
        self.fy.hide_new_for_reads = 2
        oe._exit_live(self.db, self.user, 'A', 'T', self.row(a), 'manual'); self.db.commit()
        self.fy.hide_new_for_reads = 0
        self.sync()
        oe._exit_live(self.db, self.user, 'A', 'T', self.row(b), 'manual'); self.db.commit()
        self.passes(2)
        rb = self.row(b)
        self.assertEqual((rb.status, rb.booked_qty or 0), ('closed', 0))
        self.assertNotIn('OVERFILL', rb.note or '')
        self.assertFalse([c for c in self.alerts.call_args_list if 'exit orders filled' in str(c)])
        self.assertEqual(self.fy.net(X), 0)

    def test_M1_the_exit_cap_waits_for_the_rows_own_entry_to_be_listed(self):
        from server.order_ws import apply_order_event
        a = self.open_app_long(qty=10)
        oe._exit_live(self.db, self.user, 'A', 'T', self.row(a), 'manual'); self.db.commit()
        [x] = self.fy.by_tag(f'rr{a.id}x1'); self.fy.fill(x['id'], 100.0)
        self.passes(2)
        b = oe._place_auto_order(self.db, self.user, symbol='X', side='LONG', qty=10, entry=100.0, stop=95.0,
                                 target=None, order_type='market', source='auto', margin_used=0.0, note='t', sdata={},
                                 cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        [e] = self.fy.by_tag(f'rr{b.id}')
        self.fy.fill(e['id'], 100.0)
        self.book_lag(e['id'], 2)                                            # the book shows the entry fill late
        apply_order_event(self.db, self.user, 'A', 'T', {'id': e['id'], 'status': 2, 'tradedPrice': 100.0,
                                                          'qty': 10, 'filledQty': 10})
        # Since audit L-A2 (2026-12-18) the socket never opens the row: it stays pending - nothing can be exited from
        # it - until the poll sees the fill in the order book; then the exit sells exactly the 10.
        self.assertEqual(self.row(b).status, 'pending')
        self.assertFalse(oe._exit_live(self.db, self.user, 'A', 'T', self.row(b), 'manual'))
        self.passes(3)
        self.assertEqual(self.row(b).status, 'open')
        self.fy.auto_fill_market = True
        oe._exit_live(self.db, self.user, 'A', 'T', self.row(b), 'manual'); self.db.commit()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{b.id}x1')], [10])
        self.assertEqual(self.fy.net(X), 0)

    def test_M2_an_app_row_with_fyers_flat_is_not_a_phantom_manual_position(self):
        import time as _t
        o = self.open_app_long(qty=10, age=120)
        self.assertEqual(oe._manual_positions(self.db, self.user, {'eq_net': {'X': 0}, 'ts': _t.time()}), {})


class FreshFifteenTest(OneBookTest):
    """Fresh review 15: a loss-limit flatten never lets the stock's last open row sweep the shares of another row whose
    ENTRY filled (fully or partly) at FYERS while the row is still 'pending' in the app - that row exits its own."""

    def flatten_with_pending_fill(self, fill_qty):
        from radar.utils import IST
        rows = []
        for _ in range(3):
            o = oe._place_auto_order(self.db, self.user, symbol='X', side='LONG', qty=10, entry=100.0, stop=95.0,
                                     target=None, order_type='market', source='auto', margin_used=0.0, note='t',
                                     sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
            self.db.commit(); rows.append(o)
        for o in rows[:2]:
            self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
        day = datetime.now(IST).date()
        t0 = datetime(day.year, day.month, day.day, 11, 0, tzinfo=IST)
        now = [t0]
        with patch('radar.utils.now_ist', side_effect=lambda: now[0]), \
                patch('radar.utils.is_market_day', return_value=True), \
                patch.object(oe.scanners, 'radar_state', return_value={}):
            self.passes(2)
            self.age_rows(90)
            self.passes(2)
            b = rows[2]
            self.assertEqual(self.row(b).status, 'pending')
            self.fy.fill(self.fy.by_tag(f'rr{b.id}')[0]['id'], 100.0, qty=fill_qty)   # filled at FYERS, app not told
            self.fy.auto_fill_market = True
            for i in range(12):
                now[0] = t0 + timedelta(seconds=6 * (i + 1))
                oe._flatten_user_live(self.db, self.user, 'loss'); self.db.commit()
                self.sync()
        return rows

    def test_a_pending_rows_full_entry_fill_is_not_swept_by_the_last_open_row(self):
        self.flatten_with_pending_fill(10)
        self.assertEqual(self.fy.net(X), 0)                                  # was -10: B's shares sold twice

    def test_a_pending_rows_partial_entry_fill_is_not_swept_by_the_last_open_row(self):
        self.flatten_with_pending_fill(4)
        self.assertEqual(self.fy.net(X), 0)                                  # was -4


class AbsorbAddAtCloseTest(OneBookTest):
    """The owner's FORCEMOT case, 2026-12-18 (two-way sync on): shares added by hand in FYERS, the platform's stop
    raised to cover them, and that stop filling everything BEFORE the merge had its second positions sighting. The row
    must end exactly as if the merge had happened first: the whole quantity, the weighted entry, FYERS's P&L - provided
    the order book proves the added shares' price; otherwise the old "also closed N of your own shares" close."""
    F = 'NSE:FORCEMOT-EQ'

    def setUp(self):
        super().setUp()
        oe._HELD_RAISE.clear()

    def open_app(self, sym, side, qty, entry, stop, target=None):
        self.fy.ltp[f'NSE:{sym}-EQ'] = entry
        o = oe._place_auto_order(self.db, self.user, symbol=sym, side=side, qty=qty, entry=entry, stop=stop,
                                 target=target, order_type='market', source='auto', margin_used=1234.5,
                                 note='t', sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], entry)
        self.sync()
        r = self.row(o)
        r.filled_at = datetime.utcnow() - timedelta(seconds=60)
        self.db.commit()
        bo._PNL_CACHE.clear()
        return r

    def _slow(self):
        """An engine pass on the SAME positions snapshot (passes are 5 s apart, snapshots ~45 s): never a second
        sighting, so the merge cannot happen."""
        live = [o for o in self.rows(mode='live') if o.status in ('pending', 'open')]
        oe._sync_live(self.db, self.user, live); self.db.commit()

    def _all(self, n=4):
        """Full passes as in production: a fresh snapshot each, closed rows included (the closed-row sweep)."""
        for _ in range(n):
            bo._PNL_CACHE.clear()
            oe._sync_live(self.db, self.user, self.rows(mode='live')); self.db.commit()

    def _texts(self):
        return [str(c.args[-1]) for c in self.alerts.call_args_list]

    def _state(self, o):
        r = self.row(o)
        return {c.name: getattr(r, c.name) for c in Order.__table__.columns}

    def _fill_leg(self, bid, price):
        self.fy.trigger_stop(bid) if self.fy.orders[bid]['type'] in (3, 4) else None
        self.fy.fill(bid, price)

    # ---- (1) the owner's exact case ----------------------------------------------------------------------
    def test_1_the_owners_forcemot_short_ends_as_one_14_share_trade(self):
        o = self.open_app('FORCEMOT', 'SHORT', 7, 25215.0, 25490.0)
        stop_id = o.stop_order_id
        self.assertEqual((self.fy.orders[stop_id]['qty'], self.fy.orders[stop_id]['side']), (7, BUY))
        self.fy.manual(self.F, SELL, 7, 25420.0)                             # 10:44:42 sold 7 more by hand
        self.fy.orders[stop_id]['qty'] = 14                                  # ...and raised the app's stop to 14
        self._slow(); self._slow()                                           # passes before it fills: no merge yet
        self.assertEqual((self.row(o).qty, self.fy.orders[stop_id]['qty']), (7, 14))
        self._fill_leg(stop_id, 25490.0)                                     # 10:45:41 the stop fills all 14
        self._slow()
        r = self.row(o)
        self.assertEqual((r.status, r.qty, r.exit_reason), ('closed', 14, 'stop'))
        self.assertAlmostEqual(r.fill_price, 25317.5, places=6)
        self.assertAlmostEqual(r.exit_price, 25490.0, places=6)
        self.assertEqual((r.pnl, r.gross_pnl), (-2415.0, -2415.0))
        self.assertEqual(r.note, 'Stopped out (protective stop leg). [includes 7 shares you added in FYERS]')
        self.assertEqual((r.fyers_merged, r.margin_used, int(r.booked_qty or 0)), (1, 1234.5, 0))
        self.assertEqual(r.user_fills_absorbed, 0)                           # the user sold nothing against it
        self.assertEqual(oe._own_shares_closed(r), 0)
        texts = self._texts()
        self.assertEqual(len([t for t in texts if 'now includes the 7 shares you added in FYERS' in t]), 1, texts)
        self.assertFalse(any('also closed' in t or 'reverse position' in t.lower() or 'filled 14' in t
                             for t in texts), texts)
        # every later pass: nothing changes, nothing is alerted, nothing is placed or adopted
        before, n_alerts, n_orders = self._state(o), len(texts), len(self.fy.orders)
        for _ in range(3):
            self._slow()
        self._all(5)
        self.assertEqual(self._state(o), before)
        self.assertEqual(len(self._texts()), n_alerts, self._texts())
        self.assertEqual(len(self.fy.orders), n_orders)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual((self.fy.net(self.F), self.fy.working()), (0, []))
        self.assertNotIn('OVERFILL', self.row(o).note)

    def test_1b_the_true_trade_book_price_is_used_when_the_order_book_truncates_it(self):
        self.fy.truncate_traded_price = True
        o = self.open_app('FORCEMOT', 'SHORT', 7, 25215.0, 25490.0)
        m = self.fy.manual_order(self.F, SELL, 7, type=1, limit=25420.0)
        self.fy.fill(m, 25420.0, qty=4); self.fy.fill(m, 25420.05, qty=3)    # true 25420.0214.., book shows 25420.02
        self.fy.orders[o.stop_order_id]['qty'] = 14
        self._slow()
        self._fill_leg(o.stop_order_id, 25490.0)
        self._slow()
        r = self.row(o)
        self.assertEqual((r.status, r.qty), ('closed', 14))
        self.assertAlmostEqual(r.fill_price, (7 * 25215.0 + 4 * 25420.0 + 3 * 25420.05) / 14, places=6)
        self.assertEqual(r.pnl, round(7 * 25215.0 + 4 * 25420.0 + 3 * 25420.05 - 14 * 25490.0, 2))

    # ---- (2) LONG mirror, target leg, an earlier part booking ---------------------------------------------
    def test_2_long_mirror(self):
        o = self.open_app('X', 'LONG', 3, 100.0, 95.0, target=110.0)
        self.fy.manual(X, BUY, 50, 101.0)
        self.fy.orders[o.stop_order_id]['qty'] = 53
        self.fy.orders[o.target_order_id]['qty'] = 53
        self._slow()
        self._fill_leg(o.stop_order_id, 95.0)
        self._slow()
        r = self.row(o)
        self.assertEqual((r.status, r.qty, r.exit_reason), ('closed', 53, 'stop'))
        self.assertAlmostEqual(r.fill_price, (3 * 100.0 + 50 * 101.0) / 53, places=6)
        self.assertEqual(r.pnl, round(53 * 95.0 - (3 * 100.0 + 50 * 101.0), 2))      # -315.0, FYERS's figure
        self.assertEqual(r.note, 'Stopped out (protective stop leg). [includes 50 shares you added in FYERS]')
        before, n_alerts = self._state(o), len(self._texts())
        self._all(5)
        self.assertEqual(self._state(o), before)
        self.assertEqual(len(self._texts()), n_alerts, self._texts())
        self.assertFalse(any('also closed' in t or 'reverse position' in t.lower() for t in self._texts()))
        self.assertEqual((self.fy.net(X), self.fy.working()), (0, []))

    def test_2b_the_target_leg_instead_of_the_stop(self):
        o = self.open_app('X', 'LONG', 3, 100.0, 95.0, target=110.0)
        self.fy.manual(X, BUY, 5, 102.0)
        self.fy.orders[o.stop_order_id]['qty'] = 8
        self.fy.orders[o.target_order_id]['qty'] = 8
        self._slow()
        self.fy.fill(o.target_order_id, 110.0)
        self._slow()
        r = self.row(o)
        self.assertEqual((r.status, r.qty, r.exit_reason), ('closed', 8, 'target'))
        self.assertAlmostEqual(r.fill_price, (3 * 100.0 + 5 * 102.0) / 8, places=6)
        self.assertEqual(r.pnl, round(8 * 110.0 - (3 * 100.0 + 5 * 102.0), 2))
        self.assertEqual(r.note, 'Target hit (protective target leg). [includes 5 shares you added in FYERS]')
        self._all(4)
        self.assertFalse(any('also closed' in t or 'reverse position' in t.lower() for t in self._texts()))
        self.assertEqual((self.fy.net(X), self.fy.working()), (0, []))

    def test_2c_a_part_booked_earlier_keeps_the_total_equal_to_fyers(self):
        o = self.open_app('X', 'LONG', 10, 100.0, 95.0, target=110.0)
        tgt = o.target_order_id
        self.fy.fill(tgt, 110.0, qty=4)                                      # the target part-fills 4...
        self.fy.orders[tgt]['status'] = CANCELLED                            # ...and the rest is cancelled at FYERS
        self.passes(3)
        r = self.row(o)
        self.assertEqual((r.status, int(r.booked_qty or 0), r.booked_pnl), ('open', 4, 40.0))
        self.fy.manual(X, BUY, 6, 103.0)                                     # 6 held + 6 added = 12
        self.fy.orders[r.stop_order_id]['qty'] = 12
        self._slow()
        self.assertEqual(self.row(o).qty, 10)                                # not merged yet
        self._fill_leg(r.stop_order_id, 95.0)
        self._slow()
        r = self.row(o)
        self.assertEqual((r.status, r.qty, int(r.booked_qty or 0)), ('closed', 16, 4))
        self.assertAlmostEqual(r.fill_price, (10 * 100.0 + 6 * 103.0) / 16, places=6)
        # FYERS: bought 10@100 + 6@103, sold 4@110 + 12@95 -> -38.00
        self.assertEqual(r.pnl, round(4 * 110.0 + 12 * 95.0 - (10 * 100.0 + 6 * 103.0), 2))
        self.assertIn('[includes 6 shares you added in FYERS]', r.note)
        self._all(4)
        self.assertFalse(any('also closed' in t or 'reverse position' in t.lower() for t in self._texts()))
        self.assertEqual(self.fy.net(X), 0)

    # ---- (3) anything not proven by the order book: the old close, unchanged -------------------------------
    def _old_close(self, o, own, qty=3, fill=100.0, exit_px=95.0):
        r = self.row(o)
        self.assertEqual((r.status, r.qty, r.fill_price, r.exit_reason), ('closed', qty, fill, 'stop'))
        self.assertEqual(r.pnl, round((exit_px - fill) * qty, 2))
        self.assertEqual(r.note, f'Stopped out (protective stop leg). [also closed {own} of your own shares]')
        self.assertFalse(bool(r.fyers_merged))
        texts = self._texts()
        self.assertTrue(any(f'also closed {own} of your own shares; the app booked only its {qty}.' in t
                            for t in texts), texts)
        self.assertFalse(any('now includes' in t for t in texts), texts)

    def test_3a_price_unknown_keeps_the_old_close(self):
        o = self.open_app('X', 'LONG', 3, 100.0, 95.0)
        m = self.fy.manual(X, BUY, 50, 101.0)
        self.fy.orders[m]['tradedPrice'] = 0                                 # FYERS gives no price for it...
        self.fy.trades[:] = [t for t in self.fy.trades if t['orderNumber'] != m]   # ...in the trade book either
        self.fy.orders[o.stop_order_id]['qty'] = 53
        self._slow()
        self._fill_leg(o.stop_order_id, 95.0)
        self._slow()
        self._old_close(o, 50)

    def test_3b_a_quantity_that_does_not_match_keeps_the_old_close(self):
        o = self.open_app('X', 'LONG', 3, 100.0, 95.0)
        self.fy.manual(X, BUY, 50, 101.0)
        self.fy.orders[o.stop_order_id]['qty'] = 43                          # covers only 40 of the 50 added
        self._slow()
        self._fill_leg(o.stop_order_id, 95.0)
        self._slow()
        self._old_close(o, 40)

    def test_3c_an_earlier_hand_trade_in_the_stock_keeps_the_old_close(self):
        self.fy.manual(X, BUY, 50, 99.0); self.fy.manual(X, SELL, 50, 99.5)  # a round trip by hand, before the app's
        self._all(1)
        o = self.open_app('X', 'LONG', 3, 100.0, 95.0)
        self.fy.manual(X, BUY, 50, 101.0)
        self.fy.orders[o.stop_order_id]['qty'] = 53
        self._slow()
        self._fill_leg(o.stop_order_id, 95.0)
        self._slow()
        self._old_close(o, 50)                                               # which 50 were "the added ones"? unproven

    def test_3d_a_row_with_an_earlier_merge_keeps_the_old_close(self):
        o = self.open_app('X', 'LONG', 3, 100.0, 95.0)
        self.fy.manual(X, BUY, 10, 101.0)
        self.passes(4)
        r = self.row(o)
        self.assertEqual((r.qty, r.fyers_merged), (13, 1))
        fill = r.fill_price
        self.fy.manual(X, BUY, 7, 102.0)
        self.fy.orders[r.stop_order_id]['qty'] = 20
        self._slow()
        self._fill_leg(r.stop_order_id, 95.0)
        self._slow()
        r = self.row(o)
        self.assertEqual((r.status, r.qty, r.fill_price), ('closed', 13, fill))
        self.assertIn('[also closed 7 of your own shares]', r.note)

    # ---- (4) two-way sync off: the overfill alert stands ---------------------------------------------------
    def test_4_one_book_off_changes_nothing(self):
        with patch.object(oe, '_one_book', return_value=False):
            o = self.open_app('X', 'LONG', 3, 100.0, 95.0)
            self.fy.manual(X, BUY, 50, 101.0)
            self.fy.orders[o.stop_order_id]['qty'] = 53
            self._fill_leg(o.stop_order_id, 95.0)
            self._slow()
            r = self.row(o)
            self.assertEqual((r.status, r.qty, r.fill_price, r.pnl), ('closed', 3, 100.0, -15.0))
            self.assertEqual(r.note, 'Stopped out (protective stop leg). [OVERFILL 53/3]')
            self.assertFalse(bool(r.fyers_merged))
            self.assertTrue(any('filled 53 shares against a position of 3' in t for t in self._texts()))
            self.assertFalse(any('now includes' in t for t in self._texts()))
