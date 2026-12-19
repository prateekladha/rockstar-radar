"""Trades the user places BY HAND in the same FYERS account (owner's rules, 2026-12-16):
  * the daily loss limit counts the whole intraday account; when hit, only the APP's positions are closed and the
    user is told about their manual ones;
  * manual intraday positions count towards max open positions, and the app never enters a stock that has one;
  * a manual trade in a stock the app holds never makes the app oversell or add to an opposite position;
  * funds are read on demand only, and an account event (order socket) makes the next read fresh (debounced).
Against the scriptable fake broker and a real SQLite session, like tests/test_live_e2e.py."""
import unittest
from tests.session_clock import in_session, pin_in_session   # Confirm of an ORB ticket: inside the session
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server import broker_orders as bo
from server import order_engine as oe
from server import order_ws
from server.models import Base, Order, User
from tests.fake_fyers import FakeFyers

X, Y = 'NSE:X-EQ', 'NSE:Y-EQ'
BUY, SELL = 1, -1


class ManualTradesTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()
        self.fy = FakeFyers(ltp=100.0)
        self.fy.auto_fill_market = False
        bo._GOVS.clear(); bo._BREAKERS.clear(); bo._FUNDS_CACHE.clear(); bo._PNL_CACHE.clear()
        bo._FUNDS_EVENT_AT.clear()
        oe._ALERTED.clear(); oe._TRUE_PRICED.clear(); oe._STOP_LEG_REJECTS.clear(); oe._STOP_REJECT_AT.clear(); oe._STOP_WORKING_SINCE.clear(); oe._SOCKET_OCO.clear(); oe._FLAT_WAITS.clear(); oe._HAND_STOP_ROWS.clear(); oe._ENTRY_COOLDOWN.clear(); oe._STOP_PLACE_REFUSALS.clear()
        oe._EXIT_REFUSED.clear(); oe._OWN_CANCELS.clear(); oe._SWEEP_DIRTY.clear()
        own = Mock(app_id='A', token_enc=b'x')
        self._patches = [
            patch.object(bo, '_model', return_value=self.fy),
            patch.object(bo, '_valkey_client', return_value=None),
            patch.object(oe.scanners, '_own_broker', return_value=own),
            patch.object(oe.scanners, '_token_is_fresh_today', return_value=True),
            patch('server.crypto.decrypt', return_value='T'),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.db.close(); self.engine.dispose()

    # ---- helpers ---------------------------------------------------------------------------------------
    def open_app_long(self, qty=10, entry=100.0, stop=95.0, target=None, age=60):
        o = oe._place_auto_order(self.db, self.user, symbol='X', side='LONG', qty=qty, entry=entry, stop=stop,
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

    def sync(self):
        rows = (self.db.query(Order).filter(Order.user_id == self.user.id, Order.mode == 'live',
                                            Order.status.in_(('pending', 'open'))).all())
        if rows:
            oe._sync_live(self.db, self.user, rows)
            self.db.commit()

    def row(self, o):
        self.db.expire_all()
        return self.db.get(Order, o.id)

    # ---- a manual trade in a stock the app holds -------------------------------------------------------
    def test_a_manual_opposite_trade_hands_the_position_over_instead_of_adding_to_it(self):
        o = self.open_app_long(qty=10)
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        self.fy.manual(X, SELL, 15, 99.0)                       # by hand in FYERS: the account is now net -5
        bo._PNL_CACHE.clear()
        with patch('server.notifications.notify_trade_alert') as alert:
            self.sync(); self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason), ('closed', 'manual'))
        self.assertIn('Offset by a manual FYERS trade', r.note)
        self.assertEqual(self.fy.orders[stop['id']]['status'], 1)   # the app's stop is cancelled: it would add to the short
        self.assertEqual(self.fy.net(X), -5)                        # the app sent nothing: the -5 is the user's
        self.assertEqual(alert.call_count, 1)

    def test_a_manual_part_close_is_booked_and_the_stop_shrinks_to_what_is_held(self):
        o = self.open_app_long(qty=10)
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        self.fy.ltp[X] = 102.0
        self.fy.manual(X, SELL, 4, 102.0)                       # the user sold 4 of the app's 10 by hand
        bo._PNL_CACHE.clear()
        with patch('server.notifications.notify_trade_alert'):
            self.sync()
            self.assertEqual(oe._remaining(self.row(o)), 10)    # first sighting: not booked yet
            self.sync(); self.sync()                            # confirmed on the next pass, stop resized after
        r = self.row(o)
        self.assertEqual((r.status, oe._remaining(r), r.booked_qty), ('open', 6, 4))
        self.assertAlmostEqual(r.booked_pnl, 8.0)               # 4 x (102 - 100)
        self.assertEqual(self.fy.orders[stop['id']]['qty'], 6)  # never oversells into a short
        # a square-off now exits the app's 6, not 10
        r.exit_order_id, r.exit_sent_at, r.exit_reason = oe._EXIT_WANTED, datetime.utcnow(), 'squareoff'
        self.db.commit()
        self.sync()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{o.id}x1')], [6])

    def test_a_manual_part_close_is_booked_at_the_fyers_trade_price_not_the_last_price(self):
        o = self.open_app_long(qty=10)
        self.fy.ltp[X] = 105.0                                  # the market moved on after the manual sale
        self.fy.manual(X, SELL, 4, 102.0)
        bo._PNL_CACHE.clear()
        with patch('server.notifications.notify_trade_alert'):
            self.sync(); self.sync()
        self.assertAlmostEqual(self.row(o).booked_pnl, 8.0)     # 4 x (102 - 100): FYERS's sell average, not 105

    @patch.object(oe, '_one_book', return_value=False)
    def test_a_manual_same_side_trade_does_not_change_the_apps_exit(self, _ob):
        # fyers_one_book OFF; with it on the 5 are merged into the row (tests/test_one_book.py MergeTest).
        o = self.open_app_long(qty=10)
        self.fy.manual(X, BUY, 5, 100.0)                        # the user added 5 by hand: net 15
        bo._PNL_CACHE.clear()
        r = self.row(o)
        r.exit_order_id, r.exit_sent_at, r.exit_reason = oe._EXIT_WANTED, datetime.utcnow(), 'squareoff'
        self.db.commit()
        self.sync()
        self.assertEqual([x['qty'] for x in self.fy.by_tag(f'rr{o.id}x1')], [10])   # the app's 10 only
        self.assertEqual(self.fy.net(X), 15)                    # (filled later) - the user's 5 stay theirs

    # ---- entries and the position limit -----------------------------------------------------------------
    def test_a_stock_with_a_manual_position_is_never_entered_and_counts_towards_the_limit(self):
        self.fy.manual(Y, BUY, 20, 100.0)
        self.assertEqual(oe._manual_positions(self.db, self.user), {'Y': 20})
        ctx = oe._parity_ctx(self.db, self.user, {'paper_margin_gate': True})
        self.assertIn('Y', ctx[3])                                # entry refused: "You already hold this stock from a manual trade."
        self.assertEqual(oe._slots_left(self.db, self.user, {'max_concurrent_positions': 2}, {}), 1)
        blocked, why, _ = oe._account_gate(self.db, self.user, {'max_concurrent_positions': 1}, {}, 100000.0, {})
        self.assertTrue(blocked); self.assertIn('max concurrent positions', why)

    def test_the_apps_own_fresh_fill_is_not_mistaken_for_a_manual_position(self):
        o = self.open_app_long(qty=10, age=0)                    # filled just now: the read may lag behind
        self.db.get(Order, o.id).filled_at = datetime.utcnow()
        self.db.commit()
        self.assertEqual(oe._manual_positions(self.db, self.user), {})
        self.db.get(Order, o.id).filled_at = datetime.utcnow() - timedelta(seconds=60)
        self.db.commit(); bo._PNL_CACHE.clear()
        self.assertEqual(oe._manual_positions(self.db, self.user), {})   # app 10 vs broker 10: nothing manual

    # ---- the daily loss limit covers the whole account ----------------------------------------------------
    @patch.object(oe, '_one_book', return_value=False)
    def test_manual_losses_trip_the_limit_only_app_positions_are_closed_and_the_user_is_told_once(self, _ob):
        # The pre-one-book rule (fyers_one_book OFF). With it on, everything closes: tests/test_one_book.py.
        o = self.open_app_long(qty=10)
        self.fy.report_pnl = True
        self.fy.manual(Y, BUY, 100, 100.0)
        self.fy.ltp[Y] = 50.0                                     # manual position down 5,000 (5% of 1 lakh)
        bo._PNL_CACHE.clear()
        self.assertLessEqual(oe._day_pnl(self.db, self.user, {'X': 100.0}), -5000.0)
        with patch.object(oe, '_trading_capital', return_value=100000.0), \
             patch.object(oe, '_price_map', return_value={'X': 100.0}), \
             patch('server.notifications.notify_trade_alert') as alert:
            oe._loss_guard(self.db, {'daily_max_loss_pct': 3.0})
            oe._loss_guard(self.db, {'daily_max_loss_pct': 3.0})
        self.assertEqual(len(self.fy.by_tag(f'rr{o.id}x1')), 1)  # the app's X is being closed
        self.assertFalse([x for x in self.fy.orders.values() if x['symbol'] == Y and x['orderTag'] != '2:Untagged'])
        manual_alerts = [c for c in alert.call_args_list if 'MANUAL' in str(c)]
        self.assertEqual(len(manual_alerts), 1)                   # told once, listing Y
        self.assertIn('Y +100', str(manual_alerts[0]))

    def test_the_app_figure_still_counts_when_the_broker_shows_less(self):
        o = self.open_app_long(qty=10)
        # The broker's read is stale (shows 0) while the app has marked X down 3,000: the worse figure wins.
        with patch.object(oe, '_broker_day_pnl', return_value=0.0):
            self.assertEqual(oe._day_pnl(self.db, self.user, {'X': -200.0 + 100}), (-100.0 - 100.0) * 10)
        self.assertIsNotNone(o)

    # ---- funds: on demand, refreshed after account events, never polled blindly -----------------------
    def test_an_account_event_makes_the_next_funds_read_fresh_debounced(self):
        self.assertEqual(bo.fetch_funds('A', 'T', max_age=60), 174000.0)
        self.assertEqual(bo.fetch_funds('A', 'T', max_age=60), 174000.0)
        self.assertEqual(self.fy.funds_calls, 1)                 # cached: no second call
        self.fy.available = 50000.0                              # a manual trade used margin
        mgr = order_ws.OrderSocketManager()
        with patch.object(order_ws, 'apply_order_event', return_value=False):
            mgr._on_orders(self.user.id, 'A', 'T', {'orders': {'id': '9', 'status': 2, 'source': 'M'}})
            self.assertEqual(bo.fetch_funds('A', 'T', max_age=60), 50000.0)
            self.assertEqual(self.fy.funds_calls, 2)
            mgr._on_orders(self.user.id, 'A', 'T', {'orders': {'id': '10', 'status': 2, 'source': 'M'}})
            bo.fetch_funds('A', 'T', max_age=60)
            self.assertEqual(self.fy.funds_calls, 2)              # within 30 s: no extra read
        self.assertGreaterEqual(bo.funds_reads_today('A'), 2)

    def test_a_live_entry_must_fit_what_fyers_has_available_now(self):
        cfg = {'paper_margin_gate': True, 'intraday_leverage_floor': 1.0}
        common = dict(app_id='A', token='T', side='LONG', fy_symbol=X, qty=100, entry=100.0, turnover_cr=None,
                      committed=0.0, paper_capital=1000000.0)
        with patch.object(bo, 'fetch_order_margin', return_value={'margin_total': 2000.0, 'margin_avail': 1500.0}):
            self.assertIsNone(oe._gate_entry(cfg, broker_avail=True, **common))       # used by a manual trade
            self.assertEqual(oe._gate_entry(cfg, **common), 2000.0)                    # paper: unchanged
        with patch.object(bo, 'fetch_order_margin', return_value={'margin_total': 2000.0, 'margin_avail': 9000.0}):
            self.assertEqual(oe._gate_entry(cfg, broker_avail=True, **common), 2000.0)


    # ---- review round: part-close certainty, target leg, Confirm, F&O, sanity ----------------------------
    def test_a_leg_fill_landing_between_the_reads_is_never_booked_as_a_manual_close(self):
        # The target part-fills AFTER this pass's order-book read but BEFORE its positions read: the broker looks
        # 60 short, exactly like a manual part-close (reviewer's probe_race). It must never be booked as one.
        o = self.open_app_long(qty=100, target=110.0)
        tgt = self.fy.by_tag(f'rr{o.id}t')[0]
        real = bo.fetch_positions
        def leg_fills_now(*a, **k):
            if not self.fy.orders[tgt['id']]['filledQty']:
                self.fy.fill(tgt['id'], 110.0, qty=60)
            return real(*a, **k)
        with patch.object(bo, 'fetch_positions', side_effect=leg_fills_now), \
             patch('server.notifications.notify_trade_alert'):
            for _ in range(4):
                self.sync()
        r = self.row(o)
        self.assertNotIn('PART CLOSED IN FYERS', r.note or '')
        self.assertEqual(self.fy.net(X), 40)              # 60 left through the app's own target
        self.assertEqual(oe._remaining(r) - 60 * 0, 100 - int(r.booked_qty or 0))
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        if r.status == 'open':                            # still managed: the stop covers exactly what is held
            self.assertEqual(self.fy.orders[stop['id']]['qty'], 40)

    def test_after_a_manual_part_close_the_target_shrinks_too(self):
        o = self.open_app_long(qty=100, target=110.0)
        stop, tgt = self.fy.by_tag(f'rr{o.id}s')[0], self.fy.by_tag(f'rr{o.id}t')[0]
        self.fy.manual(X, SELL, 40, 100.0)
        bo._PNL_CACHE.clear()
        with patch('server.notifications.notify_trade_alert'):
            for _ in range(3):
                self.sync()
        self.assertEqual((self.fy.orders[stop['id']]['qty'], self.fy.orders[tgt['id']]['qty']), (60, 60))
        self.fy.fill(tgt['id'], 110.0)                    # the target fills: the account ends flat, never short
        with patch('server.notifications.notify_trade_alert'):
            self.sync()
        self.assertEqual(self.fy.net(X), 0)

    @in_session                         # an ORB Confirm after 14:30 is refused by design; this test is about held stock
    def test_semi_confirm_refuses_and_cancels_a_stock_held_manually(self, _clock):
        import asyncio, json
        from server.routers import trading
        self.fy.manual(Y, BUY, 20, 100.0)
        t = Order(user_id=self.user.id, symbol=Y, side='LONG', qty=5, entry=100.0, stop=98.0, status='awaiting',
                  mode='live', source='auto', order_type='market')
        self.db.add(t); self.db.commit()
        with patch.object(oe, '_account_gate', return_value=(False, '', False)), \
             patch.object(oe, '_price_map', return_value={}), \
             patch.object(trading, '_revalidate_live_confirm', return_value=None):
            resp = asyncio.run(trading.confirm_order(t.id, user=self.user, db=self.db))
        self.assertEqual(resp.status_code, 409)
        self.assertIn('manually in FYERS', json.loads(resp.body)['error'])
        self.assertEqual(self.row(t).status, 'cancelled')
        self.assertFalse([x for x in self.fy.orders.values() if x['symbol'] == Y and x['orderTag'] != '2:Untagged'])

    def test_carried_forward_fno_never_counts(self):
        self.fy.report_pnl = True
        self.fy.manual('NSE:NIFTY26DECFUT', BUY, 75, 24000.0, product='MARGIN')
        self.fy.ltp['NSE:NIFTY26DECFUT'] = 23000.0        # -75,000 on an overnight F&O position
        bo._PNL_CACHE.clear()
        self.assertEqual(oe._manual_positions(self.db, self.user), {})
        self.assertEqual(oe._broker_day_pnl(self.db, self.user), 0.0)
        self.assertEqual(oe._slots_left(self.db, self.user, {'max_concurrent_positions': 2}, {}), 2)

    def test_an_unbelievable_unrealised_figure_is_recomputed(self):
        rows = [{'symbol': X, 'productType': 'INTRADAY', 'netQty': 10, 'ltp': 101.0, 'netAvg': 100.0,
                 'realized_profit': 0.0, 'unrealized_profit': -9_999_999.0}]
        self.assertEqual(bo._positions_by_symbol(rows, bo.EQUITY_INTRADAY_PRODUCTS)['X']['unrealized'], 10.0)
        rows[0].update(unrealized_profit=-5.0)
        self.assertEqual(bo._positions_by_symbol(rows, bo.EQUITY_INTRADAY_PRODUCTS)['X']['unrealized'], -5.0)

    def test_the_manual_alert_is_per_user(self):
        other = User(email='v@x', name='V', trading_mode='live', household_id=1)
        self.db.add(other); self.db.commit()
        self.fy.manual(Y, BUY, 20, 100.0)
        bo._PNL_CACHE.clear()
        with patch('server.notifications.notify_trade_alert') as alert:
            oe._alert_manual_on_breach(self.db, self.user, 'limit')
            oe._alert_manual_on_breach(self.db, other, 'limit')
            oe._alert_manual_on_breach(self.db, self.user, 'limit')
        self.assertEqual(alert.call_count, 2)               # once for each user, not once for everyone


    def test_an_old_cancelled_part_filled_leg_does_not_block_a_later_manual_part_close(self):
        o = self.open_app_long(qty=100)
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        self.fy.fill(stop['id'], 95.0, qty=10)              # the stop part-fills 10 ...
        self.fy.cancel_order({'id': stop['id']})            # ... and is cancelled; the app books those 10
        with patch('server.notifications.notify_trade_alert'):
            self.sync()
        self.assertEqual(oe._remaining(self.row(o)), 90)
        self.fy.manual(X, SELL, 40, 100.0)                  # then 40 are sold by hand: broker holds 50
        bo._PNL_CACHE.clear()
        with patch('server.notifications.notify_trade_alert'):
            for _ in range(4):
                self.sync()
        r = self.row(o)
        self.assertIn('PART CLOSED IN FYERS', r.note or '')
        self.assertEqual(oe._remaining(r), 50)
        live_stops = [v for v in self.fy.orders.values() if v['orderTag'].startswith(f'1:rr{o.id}s') and v['status'] == 6]
        self.assertEqual([v['qty'] for v in live_stops], [50])    # the working stop matches the broker



class StopTypeAndPriceTest(ManualTradesTest):
    """FYERS turns the app's SL-M stop into an SL-Limit; a triggered stop becomes a plain limit; the user can move
    prices in the FYERS app. Verified on the owner's account 2026-12-16."""

    def setUp(self):
        super().setUp()
        self.fy.stop_limit_conversion = True
        self.fy.strict_modify_type = True
        bo._OWN_MODIFIES.clear(); oe._PRICE_SEEN.clear()

    def test_the_stop_is_resized_as_the_stop_limit_it_became(self):
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        self.assertEqual((stop['type'], stop['stopPrice'], stop['limitPrice']), (4, 95.0, 93.6))
        self.fy.fill(self.fy.by_tag(f'rr{o.id}t')[0]['id'], 110.0, qty=4)     # target part-fills 4
        self.sync()
        self.assertEqual(stop['qty'], 6)                                       # shrunk, same type and prices
        self.assertEqual((stop['type'], stop['stopPrice'], stop['limitPrice']), (4, 95.0, 93.6))
        self.assertEqual(self.fy.modify_calls[-1]['type'], 4)

    def test_a_triggered_stop_is_left_to_fill(self):
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        self.fy.trigger_stop(stop['id'])                                       # now a type-1 limit at 93.6
        self.fy.fill(self.fy.by_tag(f'rr{o.id}t')[0]['id'], 110.0, qty=4)
        n = len(getattr(self.fy, 'modify_calls', []))
        self.sync()
        stop_mods = [m for m in getattr(self.fy, 'modify_calls', [])[n:] if m['id'] == stop['id']]
        self.assertEqual(stop_mods, [])                                        # never "re-priced" as a stop
        self.assertNotIn('STOP RESIZE FAILED', self.row(o).note or '')

    def test_a_stop_moved_in_fyers_is_adopted_not_reverted(self):
        o = self.open_app_long(qty=10, stop=95.0)
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        self.fy.user_modify(stop['id'], stopPrice=97.0, limitPrice=95.55)
        self.sync()
        self.assertEqual(self.row(o).stop, 95.0)                               # first sighting: wait
        self.sync()
        r = self.row(o)
        self.assertEqual(r.stop, 97.0)
        self.assertIn('STOP CHANGED IN FYERS', r.note)
        self.assertEqual((stop['stopPrice'], stop['limitPrice']), (97.0, 95.55))   # never put back
        self.sync()
        self.assertEqual(self.row(o).stop, 97.0)

    def test_a_target_moved_in_fyers_is_adopted_and_locked(self):
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        tgt = self.fy.by_tag(f'rr{o.id}t')[0]
        self.fy.user_modify(tgt['id'], limitPrice=112.0)
        self.sync(); self.sync()
        r = self.row(o)
        self.assertEqual((r.target, r.target_locked), (112.0, 1))
        self.assertEqual(tgt['limitPrice'], 112.0)

    def test_the_apps_own_move_is_not_mistaken_for_a_fyers_change(self):
        o = self.open_app_long(qty=10, stop=95.0)
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        book = bo.fetch_orderbook('A', 'T')                                    # read BEFORE the app moves the stop
        bo.modify_stop_leg('A', 'T', stop['id'], row=book[stop['id']], trigger=96.0, symbol=X)
        r = self.row(o); r.stop = 96.0; self.db.commit()
        for _ in range(2):
            oe._adopt_broker_prices(r, book)                                   # the stale book shows 95.0
        self.assertEqual(r.stop, 96.0)



class PnlParityTest(ManualTradesTest):
    """The app's realised P&L per stock must equal FYERS's; a gap is noted and alerted once per stock per day - but
    only on a settled picture (fresh snapshot after the last fill, nothing unbooked) seen twice."""

    def setUp(self):
        super().setUp()
        oe._PRICE_SEEN.clear(); oe._PARITY_SEEN.clear()
        self.fy.report_pnl = True

    def settle(self, r):
        r = self.row(r)
        r.filled_at = r.filled_at and r.filled_at - timedelta(seconds=120)
        r.closed_at = r.closed_at and r.closed_at - timedelta(seconds=120)
        self.db.commit()
        return r

    def close_by_stop(self):
        o = self.open_app_long(qty=10, stop=95.0)
        self.fy.fill(self.fy.by_tag(f'rr{o.id}s')[0]['id'], 95.0)
        self.sync()
        return self.settle(o)

    def parity(self):
        bo._PNL_CACHE.clear()
        return oe._pnl_parity_check(self.db, self.user, bo.broker_pnl_snapshot('A', 'T'),
                                    bo.fetch_orderbook('A', 'T'))

    def test_the_apps_pnl_matches_fyers(self):
        r = self.close_by_stop()
        self.assertEqual((r.status, r.gross_pnl), ('closed', -50.0))
        self.assertEqual(self.parity() + self.parity(), [])

    def test_a_gap_seen_on_two_fresh_snapshots_is_noted_and_alerted_once(self):
        r = self.close_by_stop()
        r.gross_pnl = r.pnl = -40.0; self.db.commit()                    # the app's books drifted
        with patch('server.notifications.notify_trade_alert') as alert:
            self.assertEqual(self.parity(), [])                          # first sighting: nothing yet
            self.assertNotIn('P&L DIFFERS', self.row(r).note or '')
            self.assertEqual(self.parity(), [('X', -40.0, -50.0)])
            self.parity()
        self.assertEqual(alert.call_count, 1)
        self.assertIn('P&L DIFFERS FROM FYERS', self.row(r).note)

    def test_a_stale_snapshot_from_before_the_stop_fill_is_not_a_gap(self):
        # reviewer's probe: the cached positions read predates the stop fill (FYERS realised 0 there)
        o = self.open_app_long(qty=10, stop=95.0)
        stale = bo.broker_pnl_snapshot('A', 'T')
        self.fy.fill(self.fy.by_tag(f'rr{o.id}s')[0]['id'], 95.0)
        self.sync()
        self.assertEqual(self.row(o).gross_pnl, -50.0)
        with patch('server.notifications.notify_trade_alert') as alert:
            for _ in range(3):
                self.assertEqual(oe._pnl_parity_check(self.db, self.user, stale, bo.fetch_orderbook('A', 'T')), [])
        alert.assert_not_called()
        self.assertNotIn('P&L DIFFERS', self.row(o).note or '')

    def test_an_unbooked_part_filled_target_is_not_a_gap(self):
        # reviewer's probe: target part-fills 4 of 10 - FYERS realised 40, the app has not booked it yet
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        self.fy.fill(self.fy.by_tag(f'rr{o.id}t')[0]['id'], 110.0, qty=4)
        self.settle(o)
        with patch('server.notifications.notify_trade_alert') as alert:
            self.assertEqual(self.parity() + self.parity(), [])
        alert.assert_not_called()

    def test_a_stock_with_manual_trades_is_not_compared(self):
        r = self.close_by_stop()
        r.gross_pnl = r.pnl = -40.0; self.db.commit()
        self.fy.manual(X, BUY, 1, 96.0); self.fy.manual(X, SELL, 1, 97.0)   # the user's own round trip
        self.assertEqual(self.parity() + self.parity(), [])

    def test_the_check_runs_inside_the_live_sync(self):
        with patch('server.notifications.notify_trade_alert') as alert:
            r = self.close_by_stop()
            r.gross_pnl = r.pnl = -40.0; self.db.commit()
            o2 = self.open_app_long(qty=5)                                   # an open row keeps the sync running
            self.settle(o2)
            for _ in range(2):
                bo._PNL_CACHE.clear(); self.sync()                           # two fresh snapshots
        self.assertEqual(sum('FYERS shows' in str(c) for c in alert.call_args_list), 1)


class TrueFillPriceTest(ManualTradesTest):
    """FYERS's order tradedPrice is the fills' average TRUNCATED to 2 decimals; fills are booked at the trade book's
    true average (owner's GLENMARK 2026-12-16: 1@3124.90 + 2@3125.00 -> 3124.96 shown, 3124.9667 true)."""

    def setUp(self):
        super().setUp()
        self.fy.truncate_traded_price = True

    def test_entry_and_exit_are_booked_at_the_true_average(self):
        o = oe._place_auto_order(self.db, self.user, symbol='X', side='LONG', qty=3, entry=3125.0, stop=3060.0,
                                 target=None, order_type='market', source='auto', margin_used=0.0,
                                 note='t', sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        eid = self.fy.by_tag(f'rr{o.id}')[0]['id']
        self.fy.fill(eid, 3124.90, qty=1); self.fy.fill(eid, 3125.00, qty=2)
        self.assertEqual(self.fy.orders[eid]['tradedPrice'], 3124.96)
        self.sync()
        r = self.row(o)
        self.assertAlmostEqual(r.fill_price, 3124.966666, places=4)
        n = self.fy.tradebook_calls
        self.sync()
        self.assertEqual(self.fy.tradebook_calls, n)                          # no fill to price: no read
        sid = self.fy.by_tag(f'rr{o.id}s')[0]['id']
        self.fy.fill(sid, 3060.05, qty=1); self.fy.fill(sid, 3060.00, qty=2)
        self.sync()
        r = self.row(o)
        self.assertEqual(r.status, 'closed')
        self.assertAlmostEqual(r.exit_price, 3060.016666, places=4)
        self.assertAlmostEqual(r.gross_pnl, round((3060.0166667 - 3124.9666667) * 3, 2), places=2)



class ReviewFollowUpTest(ManualTradesTest):
    def setUp(self):
        super().setUp()
        bo._OWN_MODIFIES.clear(); oe._PRICE_SEEN.clear(); oe._PART_CLOSE_SEEN.clear()

    def test_legs_shrink_to_the_broker_holding_on_the_first_sighting(self):
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        stop, tgt = self.fy.by_tag(f'rr{o.id}s')[0], self.fy.by_tag(f'rr{o.id}t')[0]
        self.fy.manual(X, SELL, 4, 101.0)
        bo._PNL_CACHE.clear()
        with patch('server.notifications.notify_trade_alert'):
            self.sync()
            r = self.row(o)
            self.assertEqual(oe._remaining(r), 10)                 # P&L not booked yet...
            self.assertEqual((stop['qty'], tgt['qty']), (6, 6))    # ...but the legs already match what is held
            self.sync(); self.sync()
        r = self.row(o)
        self.assertEqual((oe._remaining(r), stop['qty'], tgt['qty']), (6, 6, 6))   # never sized back up

    def test_a_stop_limit_resize_never_undoes_a_trigger_the_user_just_moved(self):
        self.fy.stop_limit_conversion = True; self.fy.strict_modify_type = True
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        self.fy.fill(self.fy.by_tag(f'rr{o.id}t')[0]['id'], 110.0, qty=4)
        book = bo.fetch_orderbook('A', 'T')                       # this pass's book: old trigger 95 / 93.6
        self.fy.user_modify(stop['id'], stopPrice=97.0, limitPrice=95.55)   # moved in FYERS right after
        r = self.row(o)
        oe._sync_open(self.db, self.user, 'A', 'T', r, book, lambda: None)
        self.assertEqual((stop['qty'], stop['stopPrice'], stop['limitPrice']), (6, 97.0, 95.55))

    def test_a_refused_dynamic_target_puts_the_row_back_unlocked(self):
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        r = self.row(o)
        tid = r.target_order_id
        self.fy.orders[tid]['status'] = 1                         # cancelled at the broker: modify will be refused
        r.target = 115.0; self.db.commit()
        oe._modify_live_targets(self.db, self.user, [r], {r.id: 110.0})
        r = self.row(o)
        self.assertEqual((r.target, r.target_locked or 0), (110.0, 0))
        self.assertIn('TARGET MODIFY FAILED', r.note)

    def test_a_second_part_close_at_an_approximate_price_says_so(self):
        o = self.open_app_long(qty=10)
        with patch('server.notifications.notify_trade_alert'):
            self.fy.manual(X, SELL, 2, 101.0); bo._PNL_CACHE.clear()
            self.sync(); self.sync()
            self.fy.manual(X, SELL, 3, 102.0); bo._PNL_CACHE.clear()
            self.sync(); self.sync()
        r = self.row(o)
        self.assertEqual(r.booked_qty, 5)
        # Since audit L-A7 (2026-12-18) each part close is priced from the user's own sell fills (2 @ 101, then 3 @ 102)
        # when they are exactly the shares gone - no longer the last price
        self.assertAlmostEqual(r.booked_pnl, 2 * 1.0 + 3 * 2.0, places=6)
        self.assertNotIn('approximate', r.note)

    def test_a_part_close_that_the_fills_cannot_prove_is_priced_approximately_and_says_so(self):
        o = self.open_app_long(qty=10)
        with patch('server.notifications.notify_trade_alert'):
            self.fy.manual(X, BUY, 4, 99.0); self.fy.manual(X, SELL, 4, 99.5)    # a hand round trip on no row
            self.fy.manual(X, SELL, 2, 101.0); bo._PNL_CACHE.clear()
            self.sync(); self.sync()
        r = self.row(o)
        self.assertEqual(r.booked_qty, 2)
        self.assertIn('approximate', r.note)



class ShortfallThenFillTest(ManualTradesTest):
    """Reviewer's R2/SF/R4/LAG/R3 probes: what happens after the legs were shrunk on a manual part-close's first
    sighting, and the trade-book budget."""

    def setUp(self):
        super().setUp()
        bo._OWN_MODIFIES.clear(); oe._PRICE_SEEN.clear(); oe._PART_CLOSE_SEEN.clear()
        oe._TARGET_BEFORE_OWN_MODIFY.clear()
        self.alert = patch('server.notifications.notify_trade_alert'); self.alert.start()
        self.addCleanup(self.alert.stop)

    def first_sighting(self, **kw):
        o = self.open_app_long(qty=10, stop=95.0, **kw)
        self.fy.manual(X, SELL, 4, 101.0)
        bo._PNL_CACHE.clear(); self.sync()
        return self.row(o)

    def passes(self, n=4):
        for _ in range(n):
            bo._PNL_CACHE.clear(); self.sync()

    def test_target_fills_the_rest_before_confirmation_row_closes_and_stop_is_cancelled(self):   # R2
        r = self.first_sighting(target=110.0)
        stop_id = r.stop_order_id
        self.fy.fill(r.target_order_id, 110.0)                   # the shrunk target (6) fills: account flat
        self.passes()
        r = self.row(r)
        self.assertEqual(r.status, 'closed')
        self.assertEqual(self.fy.net(X), 0)
        self.assertNotEqual(self.fy.orders[stop_id]['status'], 6)   # the stop no longer works on a flat account
        self.assertEqual(r.booked_qty, 4)

    def test_the_shrunk_stop_fills_before_confirmation_row_closes(self):                   # SF / R4
        r = self.first_sighting()
        self.fy.fill(r.stop_order_id, 95.0)
        self.passes()
        r = self.row(r)
        self.assertEqual((r.status, self.fy.net(X)), ('closed', 0))
        self.assertEqual(r.booked_qty, 4)

    def test_a_stop_part_fill_seen_in_positions_first_is_repaired(self):                   # LAG
        self.fy.stop_limit_conversion = True
        o = self.open_app_long(qty=10, stop=95.0)
        r = self.row(o)
        stale = bo.fetch_orderbook('A', 'T')
        self.fy.fill(r.stop_order_id, 95.0, qty=4)               # our own stop part-fills; the book lags
        with patch.object(bo, 'fetch_orderbook', side_effect=lambda *a, **k: {i: dict(v) for i, v in stale.items()}), \
             patch.object(oe, 'fetch_orderbook_after', side_effect=lambda *a, **k: {i: dict(v) for i, v in stale.items()}):
            bo._PNL_CACHE.clear(); self.sync()
        self.passes()
        r = self.row(o)
        working = [w for w in self.fy.working() if w['symbol'] == X and w['side'] == SELL]
        self.assertEqual(sum(w['qty'] - w['filledQty'] for w in working), self.fy.net(X))   # protection = held (6)
        self.assertNotIn(o.id, oe._PART_CLOSE_SEEN)

    def test_a_part_filled_leg_does_not_read_the_trade_book_every_pass(self):              # R3
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        self.fy.fill(self.row(o).target_order_id, 110.0, qty=4)
        n = self.fy.tradebook_calls
        for _ in range(10):
            self.sync()
        self.assertEqual(self.fy.tradebook_calls, n)

    def test_trade_book_price_is_used_only_when_its_quantity_matches(self):
        self.fy.truncate_traded_price = True
        o = oe._place_auto_order(self.db, self.user, symbol='X', side='LONG', qty=3, entry=3125.0, stop=3060.0,
                                 target=None, order_type='market', source='auto', margin_used=0.0,
                                 note='t', sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        eid = self.fy.by_tag(f'rr{o.id}')[0]['id']
        self.fy.fill(eid, 3124.90, qty=1); self.fy.fill(eid, 3125.00, qty=2)
        self.fy.trades = [t for t in self.fy.trades if not (t['orderNumber'] == eid and t['tradePrice'] == 3125.00)]
        self.sync()                                              # trade book has 1 of the 3 fills: not trusted
        self.assertEqual(self.row(o).fill_price, 3124.96)

    def test_dynamic_target_restore_rules(self):
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        r = self.row(o)
        # broker unreachable: rows go back to the broker's price, never locked
        r.target = 115.0; self.db.commit()
        with patch.object(oe.scanners, '_own_broker', return_value=None):
            oe._modify_live_targets(self.db, self.user, [r], {r.id: 110.0})
        r = self.row(o)
        self.assertEqual((r.target, r.target_locked or 0), (110.0, 0))
        # an uncertain modify that did NOT take: the order book's old price is taken back, unlocked
        r.target = 115.0; self.db.commit()
        with patch.object(bo, 'modify_live_order', side_effect=bo.BrokerUncertain('read timed out')):
            oe._modify_live_targets(self.db, self.user, [r], {r.id: 110.0})
        self.passes(2)
        r = self.row(o)
        self.assertEqual((r.target, r.target_locked or 0), (110.0, 0))
        self.assertNotIn('TARGET CHANGED IN FYERS', r.note or '')



class FlatGuardAndShortfallTest(ShortfallThenFillTest):
    """Reviewer's third pass: R6 (an empty positions reply is not 'flat') and R5 (a part fill during a manual
    shortfall must not drop it or cancel a filling leg)."""

    def setUp(self):
        super().setUp()
        oe._FLAT_SEEN.clear()

    def test_an_empty_positions_reply_never_cancels_the_legs(self):                       # R6
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        self.fy.fill(self.row(o).target_order_id, 110.0, qty=4)
        self.fy.empty_positions = True                         # FYERS glitch: ok + empty list while 6 held
        for _ in range(3):
            bo._PNL_CACHE.clear(); self.sync()
        self.fy.empty_positions = False
        r = self.row(o)
        self.assertEqual(r.status, 'open')
        working = [v for v in self.fy.orders.values() if v['status'] == 6 and v['side'] == SELL]
        self.assertTrue(any(v['type'] in (3, 4) for v in working))      # the stop is still there

    def test_flat_must_be_seen_twice_before_legs_are_cancelled(self):
        o = self.open_app_long(qty=10, stop=95.0, target=110.0)
        r = self.row(o)
        stop_id = r.stop_order_id
        self.fy.fill(r.target_order_id, 110.0, qty=4)
        self.fy.manual(X, SELL, 6, 109.0)                       # the user sells the rest: listed flat
        bo._PNL_CACHE.clear(); self.sync()
        self.assertEqual(self.fy.orders[stop_id]['status'], 6)  # first flat read: nothing cancelled yet
        bo._PNL_CACHE.clear(); self.sync()
        r = self.row(o)
        self.assertEqual(r.status, 'closed')
        self.assertNotEqual(self.fy.orders[stop_id]['status'], 6)

    def test_a_target_part_fill_during_a_manual_shortfall_keeps_it(self):                 # R5
        r = self.first_sighting(target=110.0)
        stop_id, tgt_id = r.stop_order_id, r.target_order_id
        self.fy.fill(tgt_id, 110.0, qty=2)                      # held now 4 (10 - 4 manual - 2 target)
        self.passes()
        r = self.row(r)
        self.assertEqual(r.status, 'open')
        self.assertEqual(self.fy.orders[tgt_id]['status'], 6)   # the filling target was not cancelled
        self.assertEqual(oe._remaining(r), 6)                   # manual 4 booked
        self.assertEqual(self.fy.orders[stop_id]['qty'] - self.fy.orders[stop_id]['filledQty'], 4)   # = held



class LegSizeWithOneBookOffTest(ShortfallThenFillTest):
    """Leg sizes with the one book OFF: a leg always covers the row's own shares - a quantity the user raised or lowered
    in FYERS is set back. ("Your quantity wins" was removed on 2026-12-16: the one book merges such shares instead.)"""

    def setUp(self):
        super().setUp()
        bo.OWN_LEG_QTY.clear()
        self.fy.stop_limit_conversion = True; self.fy.strict_modify_type = True
        p = patch.object(oe, '_one_book', return_value=False)
        p.start(); self.addCleanup(p.stop)

    def raised(self):
        o = self.open_app_long(qty=3, stop=95.0, target=110.0)
        r = self.row(o)
        self.fy.manual(X, BUY, 50, 100.0)
        self.fy.user_modify(r.stop_order_id, qty=53); self.fy.user_modify(r.target_order_id, qty=53)
        self.passes(3)
        return self.row(o)

    def test_a_quantity_the_user_lowered_below_the_apps_own_is_raised_back(self):
        o = self.open_app_long(qty=10, stop=95.0)
        r = self.row(o)
        self.fy.user_modify(r.stop_order_id, qty=4)
        self.passes(2)
        r = self.row(o)
        self.assertEqual(self.fy.orders[r.stop_order_id]['qty'], 10)       # the app's 10 shares stay protected
        self.assertIn('LEG QTY RESTORED', r.note)

    def test_a_raised_quantity_is_set_back_to_the_rows_own(self):
        r = self.raised()
        self.assertEqual(self.fy.orders[r.stop_order_id]['qty'], 3)        # shrunk to the app's own
