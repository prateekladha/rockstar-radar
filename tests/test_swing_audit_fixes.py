"""Swing audit (2026-12-19): failing-first tests for the swing loopholes found in the end-to-end trace.

  1. live fills booked NO charges (cost None) - live swing P&L was gross while paper was net of 0.25 %/side;
  2. a broker REJECTION (e.g. a CNC sell without DDPI/eDIS) sent no Telegram alert - the rebalance's buys were then
     held back silently;
  3. T1 shares reported only in `qty_t1` were not counted as held;
  4. the stored broker snapshot is older than the last fills -> the newest buys were shown as "sold outside the app"
     and left out of the account figure for the whole month (no broker read happens again until the next rebalance);
  5. a queued/unfilled live order died on its first fill day, while the model (and paper) carry an unfilled order
     up to 5 sessions - live drifted from the model (e.g. a stock stuck at its circuit for one day);
  6. paper filled a rebalance's buys even when one of its sells was skipped / never filled (live holds them back),
     and could spend more than the paper cash;
  7. a split / bonus re-stated the MODEL's holdings but not the users' ledgers: a live sell would be for the old share
     count and the value halved.
"""
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from server import capital, charges, swing, swing_orders
from server.models import SwingBars, SwingOrder

from tests import test_swing_orders as T

at = T.at
Base_ = T.Base_


class DeliveryChargesTest(Base_):
    setUp, place, fill_all = T.LiveTest.setUp, T.LiveTest.place, T.LiveTest.fill_all

    def test_delivery_leg_charges_follow_the_fyers_rate_card(self):
        b = charges.delivery_leg_charges('BUY', 100000.0)
        # brokerage min(20, 0.3 %) = 20; STT 0.1 % = 100; stamp 0.015 % = 15; exch 0.0030699 % = 3.07
        self.assertEqual((b['brokerage'], b['stt'], b['stamp'], b['dp']), (20.0, 100.0, 15.0, 0.0))
        s = charges.delivery_leg_charges('SELL', 100000.0)
        self.assertEqual((s['stt'], s['stamp'], s['dp']), (100.0, 0.0, 14.75))   # DP ₹12.5 + 18 % GST, sell only
        self.assertGreater(s['total'], b['total'] - 15.0)

    def test_a_live_fill_records_its_delivery_charges(self):
        self.place(); self.fill_all()
        sell = self.orders(self.u, side='SELL')[0]
        want = charges.delivery_leg_charges('SELL', sell.fill_price * sell.filled_qty)['total']
        self.assertAlmostEqual(sell.cost, want, places=2)
        self.place('09:28'); self.fill_all()
        for o in self.orders(self.u, side='BUY'):
            self.assertAlmostEqual(o.cost, charges.delivery_leg_charges('BUY', o.fill_price * o.filled_qty)['total'], 2)

    def test_a_hand_settled_fill_records_charges_too(self):
        from server import broker_orders as bo
        self.place(); self.fill_all()
        b1 = self.orders(self.u, side='BUY')[0]
        self.place_effect = {b1.symbol: bo.BrokerUncertain('no reply')}
        self.place('09:28')
        self.db.refresh(b1)
        b1.status = 'unconfirmed'; self.db.commit()
        o = swing_orders.resolve(self.db, self.u, b1.id, filled=True, qty=b1.qty, price=100.0)
        self.assertAlmostEqual(o.cost, charges.delivery_leg_charges('BUY', 100.0 * b1.qty)['total'], 2)


class RejectionAlertTest(Base_):
    setUp, place, fill_all = T.LiveTest.setUp, T.LiveTest.place, T.LiveTest.fill_all

    def test_a_sell_rejected_in_the_order_book_alerts_once(self):
        with patch('server.notifications.notify_trade_alert') as alert:
            self.place()
            self.fill_all('rejected')                                     # e.g. no DDPI / eDIS
            self.fill_all('rejected')
        msgs = [c.args[2] for c in alert.call_args_list]
        self.assertEqual(len([m for m in msgs if 'S039' in m and 'rejected' in m.lower()]), 1)
        self.assertTrue(any('DDPI' in m for m in msgs))

    def test_a_send_refused_by_the_broker_alerts(self):
        from server import broker_orders as bo
        self.place_effect = {self.out: bo.OrderError('RMS: eDIS authorisation required')}
        with patch('server.notifications.notify_trade_alert') as alert:
            self.place()
        self.assertEqual(alert.call_count, 1)
        self.assertIn('S039', alert.call_args.args[2])


class T1HoldingsTest(Base_):
    def _read(self, hold, pos=()):
        from server import broker_orders as bo

        class Fy:
            def holdings(self): return {'s': 'ok', 'holdings': hold}
            def positions(self): return {'s': 'ok', 'netPositions': list(pos)}
        with patch.object(bo, '_model', return_value=Fy()):
            return bo.fetch_delivery_holdings('APPT1-1', 't')

    def test_t1_quantity_counts_without_double_counting(self):
        self.assertEqual(self._read([{'symbol': 'NSE:A-EQ', 'quantity': 0, 'qty_t1': 5, 'holdingType': 'T1'}]),
                         {'NSE:A-EQ': 5})                                  # T1 reported only in qty_t1
        self.assertEqual(self._read([{'symbol': 'NSE:A-EQ', 'quantity': 5, 'qty_t1': 5, 'holdingType': 'T1'}]),
                         {'NSE:A-EQ': 5})                                  # never 10
        self.assertEqual(self._read([{'symbol': 'NSE:A-EQ', 'quantity': 8, 'qty_t1': 0, 'holdingType': 'HLD'},
                                     {'symbol': 'NSE:A-EQ', 'quantity': 2, 'qty_t1': 2, 'holdingType': 'T1'}]),
                         {'NSE:A-EQ': 10})


class StaleSnapshotTest(Base_):
    setUp, place, fill_all = T.LiveTest.setUp, T.LiveTest.place, T.LiveTest.fill_all

    def _bought(self):
        self.place(); self.fill_all()
        self.place('09:28')                                               # the broker snapshot is read HERE...
        for o in self.orders(self.u, side='BUY'):                         # (the fake broker does not know them yet)
            pass
        self.fill_all()                                                   # ...and the buys fill after it
        return [o for o in self.orders(self.u, side='BUY') if o.status == 'filled']

    def test_fills_newer_than_the_broker_snapshot_are_not_called_sold_outside(self):
        bought = self._bought()
        self.assertTrue(bought)
        view = swing_orders.user_view(self.db, self.u)
        self.assertEqual(view['sold_outside'], [])
        self.assertEqual({h['symbol'] for h in view['holdings']}, {o.symbol for o in bought})
        value, _cost = capital._swing_book(self.db, self.u, 'live')
        self.assertGreater(value, 0)

    def test_a_daily_broker_check_refreshes_the_snapshot_without_open_orders(self):
        bought = self._bought()
        self.broker = {o.symbol: o.filled_qty for o in bought}
        nxt = self.dd[self.D + 2]
        with patch('radar.utils.is_market_day', return_value=True):
            swing_orders.run_execution(self.db, now=at(nxt, '09:25'))
            snap = swing_orders._get(self.db, f'broker:{self.u.id}')
            self.assertEqual(snap['day'], nxt)
            self.assertEqual(snap['holdings'], self.broker)
            from server import broker_orders as bo
            with patch.object(bo, 'fetch_delivery_holdings') as again:
                swing_orders.run_execution(self.db, now=at(nxt, '09:40'))
            again.assert_not_called()                                     # once a day


class CarryOverTest(Base_):
    """An order not done on its fill day is carried to the next session, as the model carries its own unfilled
    orders (swing.MAX_PENDING_TRIES fill days in all) - never a rejected one, never one the user cancelled."""
    setUp, place, fill_all = T.LiveTest.setUp, T.LiveTest.place, T.LiveTest.fill_all

    def test_a_sell_stuck_at_its_circuit_is_tried_again_the_next_session(self):
        from server import broker_orders as bo
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        book = {sell.broker_order_id: {'status': 'pending', 'traded_price': None, 'tag': f'sw{sell.id}', 'filled_qty': 0}}
        swing_orders.expire_due(self.db, at(self.fill, '15:00'))
        for o in self.orders(self.u, side='BUY'):
            self.assertEqual((o.status, o.fill_day), ('queued', self.dd[self.D + 2]))   # held back, carried
        with patch.object(bo, 'fetch_orderbook', return_value=book):
            swing_orders.sync_live(self.db, at(self.fill, '15:33'))       # the day order ended unfilled
        self.db.refresh(sell)
        self.assertEqual((sell.status, sell.fill_day, sell.broker_order_id), ('queued', self.dd[self.D + 2], None))
        self.assertIn(book and list(book)[0], sell.note)                  # the old broker id is kept in the note
        self.calls.clear()
        swing_orders.place_queued_live(self.db, at(self.dd[self.D + 2], '09:25'))
        self.assertEqual([c[0] for c in self.calls], ['SELL'])

    def test_carried_at_most_until_the_models_limit_then_expired(self):
        swing_orders.expire_due(self.db, at(self.fill, '15:00'))          # queued sell + buys never placed (no pass)
        for i in range(2, swing.MAX_PENDING_TRIES + 1):
            swing_orders.expire_due(self.db, at(self.dd[self.D + i], '15:00'))
        st = {o.status for o in self.orders(self.u)}
        self.assertEqual(st, {'expired'})
        self.assertEqual(self.orders(self.u, side='SELL')[0].fill_day, self.dd[self.D + swing.MAX_PENDING_TRIES])

    def test_rejected_or_user_cancelled_orders_are_not_carried_and_their_buys_expire(self):
        self.place(); self.fill_all('rejected')
        swing_orders.expire_due(self.db, at(self.fill, '15:00'))
        self.assertEqual(self.orders(self.u, side='SELL')[0].status, 'rejected')
        self.assertEqual({o.status for o in self.orders(self.u, side='BUY')}, {'expired'})

    def test_a_cancel_by_the_user_in_fyers_is_never_resent(self):
        from server import broker_orders as bo
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        book = {sell.broker_order_id: {'status': 'cancelled', 'traded_price': None, 'tag': f'sw{sell.id}', 'filled_qty': 0}}
        with patch.object(bo, 'fetch_orderbook', return_value=book):
            swing_orders.sync_live(self.db, at(self.fill, '11:00'))      # seen during the session: the user's cancel
        self.db.refresh(sell)
        self.assertEqual(sell.status, 'cancelled')

    def test_awaiting_semi_orders_still_expire(self):
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        self.u.settings.data = {'swing_exec_mode': 'semi', 'swing_share_pct': 100}; self.db.commit()
        self.gen()
        swing_orders.expire_due(self.db, at(self.fill, '15:00'))
        self.assertEqual({o.status for o in self.orders(self.u)}, {'expired'})


class PaperParityTest(Base_):
    def test_a_skipped_paper_sell_holds_the_rebalances_buys_back(self):
        u = self.user('paper', 'semi', capital=500000)
        out = 'NSE:S039-EQ'
        self.held(u, out, 7)
        self.gen()
        swing_orders.skip(self.db, u, self.orders(u, side='SELL')[0].id)
        for o in self.orders(u, side='BUY'):
            swing_orders.confirm(self.db, u, o.id, now=at(self.day, '18:00'))
        self.store(self.D + 1)
        swing_orders.fill_paper(self.db)
        buys = self.orders(u, side='BUY')
        self.assertEqual({o.status for o in buys}, {'expired'})
        self.assertIn('skipped', buys[0].error)

    def test_a_paper_buy_never_spends_more_than_the_paper_cash(self):
        u = self.user('paper', 'auto', capital=1000000)
        self.gen()
        u.settings.data = {**u.settings.data, 'capital_inr': 300000}       # the account shrank after sizing
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(u.settings, 'data'); self.db.commit()
        self.store(self.D + 1)
        swing_orders.fill_paper(self.db)
        spent = sum(o.filled_qty * o.fill_price + o.cost for o in self.orders(u) if o.status == 'filled')
        self.assertLessEqual(spent, 300000 + 0.01)
        self.assertTrue(any(o.status == 'expired' and 'paper cash' in (o.error or '') for o in self.orders(u)))


class CorporateActionTest(Base_):
    def test_a_bonus_restates_users_holdings_once(self):
        live = self.user('live', 'auto')
        paper = self.user('paper', 'auto')
        sym = 'NSE:S005-EQ'
        self.held(live, sym, 10, mode='live', price=200.0)
        self.held(paper, sym, 7, mode='paper', price=200.0)
        n = swing_orders.apply_corporate_actions(self.db, {sym: 0.5}, {}, self.day)
        self.db.commit()
        self.assertEqual(n, 2)
        h = swing_orders.holdings(self.db, live.id, 'live')[sym]
        self.assertEqual((h['qty'], round(h['avg'], 2)), (20, 100.0))
        self.assertEqual(swing_orders.holdings(self.db, paper.id, 'paper')[sym]['qty'], 14)
        self.assertEqual(swing_orders.realized(self.db, live.id, 'live'), 0.0)
        swing_orders.apply_corporate_actions(self.db, {sym: 0.5}, {}, self.day)   # the same ratio again: no-op
        self.db.commit()
        self.assertEqual(swing_orders.holdings(self.db, live.id, 'live')[sym]['qty'], 20)

    def test_recompute_applies_the_restatement_to_user_ledgers(self):
        u = self.user('live', 'auto')
        sym = 'NSE:S005-EQ'
        self.held(u, sym, 10, mode='live', price=200.0)
        swing._put(self.db, 'restated', {sym: 0.5})
        uni = [s for s in self.bars if s != swing.BENCH]
        with patch.object(swing, 'universe_symbols', return_value=uni), \
             patch.object(swing, 'final_day_cutoff', return_value=self.day), \
             patch.object(swing_orders, '_now', return_value=at(self.day, '16:20')):
            swing.recompute(self.db)
        self.assertEqual(swing_orders.holdings(self.db, u.id, 'live')[sym]['qty'], 20)
        self.assertEqual(swing._get(self.db, 'restated'), {})

    def test_bought_after_the_ex_date_is_judged_by_time_not_price(self):
        # reviewer probe AdjAfterExDateLiveFill: a live buy ON the ex-date filled 3 % off the re-stated open must not
        # be restated (10 would become 20)
        u = self.user('live', 'auto')
        sym = 'NSE:S005-EQ'
        rows = json.loads(self.db.get(SwingBars, sym).bars)
        d, opn = rows[-1][0], rows[-1][1]
        self.db.add(SwingOrder(user_id=u.id, day=d, fill_day=d, symbol=sym, side='BUY', qty=10, status='filled',
                               mode='live', fill_price=opn * 1.03, filled_qty=10, filled_at=datetime(2025, 12, 31)))
        self.db.commit()
        n = swing_orders.apply_corporate_actions(self.db, {sym: 0.5}, {sym: rows}, self.day, {sym: d})
        self.db.commit()
        self.assertEqual((n, swing_orders.holdings(self.db, u.id, 'live')[sym]['qty']), (0, 10))

    def test_only_the_shares_bought_before_the_ex_date_are_restated(self):
        u = self.user('live', 'auto')
        sym = 'NSE:S005-EQ'
        self.held(u, sym, 10, mode='live', price=200.0)                  # 2025-01-03: old terms
        self.db.add(SwingOrder(user_id=u.id, day='2025-06-02', fill_day='2025-06-03', symbol=sym, side='BUY', qty=4,
                               status='filled', mode='live', fill_price=100.0, filled_qty=4, filled_at=datetime(2025, 6, 3)))
        self.db.commit()
        swing_orders.apply_corporate_actions(self.db, {sym: 0.5}, {}, self.day, {sym: '2025-06-01'})
        self.db.commit()
        self.assertEqual(swing_orders.holdings(self.db, u.id, 'live')[sym]['qty'], 24)    # 10 -> 20, plus the 4

    def test_paper_and_live_holdings_of_the_same_user_and_stock(self):
        # reviewer probe AdjBothModes (BLOCKER): two restatement rows for one user/day/symbol used to break the unique
        # key -> recompute raised every day
        u = self.user('live', 'auto')
        sym = 'NSE:S005-EQ'
        self.held(u, sym, 10, mode='paper', price=200.0)
        self.db.add(SwingOrder(user_id=u.id, day='2025-02-03', fill_day='2025-02-04', symbol=sym, side='BUY', qty=6,
                               status='filled', mode='live', fill_price=200.0, filled_qty=6, filled_at=datetime(2025, 2, 4)))
        self.db.commit()
        swing._put(self.db, 'restated', {sym: 0.5})
        uni = [s for s in self.bars if s != swing.BENCH]
        with patch.object(swing, 'universe_symbols', return_value=uni), \
             patch.object(swing, 'final_day_cutoff', return_value=self.day), \
             patch.object(swing_orders, '_now', return_value=at(self.day, '16:20')):
            swing.recompute(self.db)
        self.assertEqual(swing_orders.holdings(self.db, u.id, 'paper')[sym]['qty'], 20)
        self.assertEqual(swing_orders.holdings(self.db, u.id, 'live')[sym]['qty'], 12)
        self.assertEqual(swing._get(self.db, 'restated'), {})

    def test_a_failing_user_restatement_never_stops_the_model_and_is_retried(self):
        u = self.user('paper', 'auto')
        sym = 'NSE:S005-EQ'
        self.held(u, sym, 10, mode='paper', price=200.0)
        swing._put(self.db, 'restated', {sym: 0.5})
        uni = [s for s in self.bars if s != swing.BENCH]
        with patch.object(swing, 'universe_symbols', return_value=uni), \
             patch.object(swing, 'final_day_cutoff', return_value=self.day), \
             patch.object(swing_orders, '_now', return_value=at(self.day, '16:20')):
            with patch.object(swing_orders, 'apply_corporate_actions', side_effect=RuntimeError('boom')):
                out = swing.recompute(self.db)                            # no exception
            self.assertEqual(out['day'], self.day)
            self.assertIsNotNone(swing._get(self.db, 'portfolio'))
            self.assertEqual(swing._get(self.db, 'restated_users'), {sym: 0.5})
            self.assertTrue(any('split/bonus' in b for b in swing_orders.user_view(self.db, u)['live_blockers']))
            self.store(self.D + 1)
            with patch.object(swing, 'final_day_cutoff', return_value=self.fill):
                swing.recompute(self.db)                                  # retried
        self.assertEqual(swing_orders.holdings(self.db, u.id, 'paper')[sym]['qty'], 20)
        self.assertEqual(swing._get(self.db, 'restated_users'), {})

    def test_ex_date_is_found_where_old_and_new_histories_stop_differing(self):
        old = [[f'2025-01-{d:02d}', 0, 0, 0, 200.0, 1] for d in range(1, 11)]
        new = [[f'2025-01-{d:02d}', 0, 0, 0, 100.0 if d < 8 else 200.0, 1] for d in range(1, 11)]
        self.assertEqual(swing.ex_date(old, new, 0.5), '2025-01-08')
        new2 = [[r[0], 0, 0, 0, 100.0, 1] for r in old] + [['2025-01-13', 0, 0, 0, 100.0, 1]]
        self.assertEqual(swing.ex_date(old, new2, 0.5), '2025-01-13')    # nothing stored after it yet


class MissedRebalanceTest(Base_):
    def test_a_late_refresh_that_decides_and_fills_in_one_go_is_shown(self):
        u = self.user('paper', 'auto')
        uni = [s for s in self.bars if s != swing.BENCH]
        self.store(self.D - 1)
        with patch.object(swing, 'universe_symbols', return_value=uni), \
             patch.object(swing_orders, '_now', return_value=at(self.dd[self.D - 1], '16:20')):
            pf0 = swing.step_portfolio(None, self._cut(self.D - 1), self.dd[self.D - 1])
            pf0['pending'], pf0['since_rebalance'] = None, swing.REBALANCE_EVERY - 1   # due on day D
            swing._put(self.db, 'portfolio', pf0)
        self.store(self.D + 1)                                          # D's job never ran; D+1's catches up
        with patch.object(swing, 'universe_symbols', return_value=uni), \
             patch.object(swing_orders, '_now', return_value=at(self.fill, '16:20')):
            swing.recompute(self.db, self.fill)
        self.assertEqual(self.orders(u), [])
        self.assertEqual(swing._get(self.db, 'missed')['decided'], self.day)
        view = swing_orders.user_view(self.db, u)
        self.assertTrue(any('processed late' in b for b in view['live_blockers']))


class CarryAtCloseTimingTest(Base_):
    """Reviewer probe ExpiredAtClose: FYERS may show an unfilled DAY order as Canceled or Expired after the close."""
    setUp, place, fill_all = T.LiveTest.setUp, T.LiveTest.place, T.LiveTest.fill_all

    def _end(self, row, hhmm):
        from server import broker_orders as bo
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        book = {sell.broker_order_id: {'tag': f'sw{sell.id}', 'filled_qty': 0, 'traded_price': None, **row}}
        if hhmm >= '15:00':
            swing_orders.expire_due(self.db, at(self.fill, '15:00'))
        with patch.object(bo, 'fetch_orderbook', return_value=book):
            swing_orders.sync_live(self.db, at(self.fill, hhmm))
        swing_orders.expire_due(self.db, at(self.fill, '15:34'))
        self.db.refresh(sell)
        return sell

    def test_a_canceled_1_after_the_close_is_the_owners_and_is_not_carried(self):
        # round 3 (reviewer PROBE5): FYERS has no who-cancelled field, so a 0-fill Canceled is never resent
        sell = self._end({'status': 'cancelled', 'raw_status': 1}, '15:33')
        self.assertEqual(sell.status, 'cancelled')
        swing_orders.expire_due(self.db, at(self.dd[self.D + 2], '15:00'))       # its buys go no further
        self.assertEqual({o.status for o in self.orders(self.u, side='BUY')}, {'expired'})

    def test_expired_status_7_is_carried(self):
        sell = self._end({'status': 'cancelled', 'raw_status': 7}, '15:33')
        self.assertEqual(sell.status, 'queued')

    def test_a_cancel_seen_during_the_session_is_the_users_and_is_not_resent(self):
        sell = self._end({'status': 'cancelled', 'raw_status': 1}, '14:10')
        self.assertEqual(sell.status, 'cancelled')
        self.assertEqual({o.status for o in self.orders(self.u, side='BUY')}, {'expired'})


class BookRawStatusTest(T.unittest.TestCase):
    def test_the_book_keeps_the_raw_status(self):
        from server import broker_orders as bo

        class Fy:
            def orderbook(self):
                return {'s': 'ok', 'orderBook': [{'id': 'A1', 'status': 7, 'orderTag': '1:sw1', 'message': 'expired'}]}
        with patch.object(bo, '_model', return_value=Fy()):
            row = bo.fetch_orderbook('APPRAW-1', 't')['A1']
        self.assertEqual((row['status'], row['raw_status']), ('cancelled', 7))


class ManualModeTest(Base_):
    """swing_exec_mode = 'advise' (shown as Manual): advice rows, nothing sent until the owner taps Place."""
    setUp_live = T.LiveTest.setUp

    def setUp(self):
        self.setUp_live()
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        self.u.settings.data = {'swing_exec_mode': 'advise', 'swing_share_pct': 100}; self.db.commit()
        self.gen()

    def test_rebalance_becomes_advice_and_nothing_is_sent_by_itself(self):
        rows = self.orders(self.u)
        self.assertTrue(rows and {o.status for o in rows} == {'advice'})
        with patch('radar.utils.is_market_day', return_value=True):
            for hhmm in ('09:20', '09:40', '15:00'):
                swing_orders.run_execution(self.db, now=at(self.fill, hhmm))
        self.assertEqual(self.calls, [])
        self.assertEqual({(o.status, o.fill_day) for o in self.orders(self.u)}, {('advice', self.dd[self.D + 2])})  # carried
        self.assertEqual(swing_orders.user_view(self.db, self.u)['advice'], len(rows))

    def test_place_sends_one_tagged_cnc_order_with_the_owners_quantity(self):
        buy = self.orders(self.u, side='BUY')[0]
        o = swing_orders.place_advice(self.db, self.u, buy.id, qty=1, now=at(self.fill, '10:00'))
        self.assertEqual((o.status, o.qty), ('placed', 1))
        self.assertEqual(self.calls, [('BUY', buy.symbol, 1, f'sw{buy.id}')])     # the sell advice did not hold it
        with self.assertRaises(swing_orders.SwingError):
            swing_orders.place_advice(self.db, self.u, buy.id, now=at(self.fill, '10:00'))   # only once
        other = self.orders(self.u, side='BUY')[1]
        for bad in (0, other.qty + 1, 1.5, 'x', True):
            with self.subTest(q=bad), self.assertRaises(swing_orders.SwingError):
                swing_orders.place_advice(self.db, self.u, other.id, qty=bad, now=at(self.fill, '10:00'))

    def test_place_outside_the_session_waits_for_the_next_one(self):
        buy = self.orders(self.u, side='BUY')[0]
        o = swing_orders.place_advice(self.db, self.u, buy.id, now=at(self.day, '18:00'))
        self.assertEqual((o.status, o.fill_day), ('queued', self.fill))
        self.assertEqual(self.calls, [])
        swing_orders.place_queued_live(self.db, at(self.fill, '09:25'))
        self.assertEqual(len(self.calls), 1)

    def test_a_placed_sell_that_is_rejected_still_holds_buys_and_alerts(self):
        from server import broker_orders as bo
        sell = self.orders(self.u, side='SELL')[0]
        self.place_effect = {sell.symbol: bo.OrderError('RMS: eDIS authorisation required')}
        with patch('server.notifications.notify_trade_alert') as alert:
            swing_orders.place_advice(self.db, self.u, sell.id, now=at(self.fill, '10:00'))
        alert.assert_called_once()
        buy = self.orders(self.u, side='BUY')[0]
        o = swing_orders.place_advice(self.db, self.u, buy.id, now=at(self.fill, '10:01'))
        self.assertEqual(o.status, 'queued')
        self.assertIn('rejected', o.error)

    def test_capital_room_still_applies(self):
        self.account(self.u, self.fill, 1000.0)                                     # a tiny account today
        buy = self.orders(self.u, side='BUY')[0]
        o = swing_orders.place_advice(self.db, self.u, buy.id, now=at(self.fill, '10:00'))
        self.assertEqual(o.status, 'queued')
        self.assertIn('Waiting for funds', o.error)
        self.assertEqual(self.calls, [])

    def test_place_refused_unless_the_mode_is_manual(self):
        buy = self.orders(self.u, side='BUY')[0]
        self.u.settings.data = {'swing_exec_mode': 'manual', 'swing_share_pct': 100}; self.db.commit()
        with self.assertRaises(swing_orders.SwingError):
            swing_orders.place_advice(self.db, self.u, buy.id, now=at(self.fill, '10:00'))

    def test_api_route(self):
        import asyncio
        from server.routers import swing as r

        class Req:
            def __init__(self, body): self.body = body
            async def json(self): return self.body
        buy = self.orders(self.u, side='BUY')[0]
        with patch.object(swing_orders, '_now', return_value=at(self.fill, '10:00')):
            out = asyncio.run(r.place_swing_advice(buy.id, Req({'qty': 2}), user=self.u, db=self.db))
        self.assertEqual((out['order']['status'], out['order']['qty']), ('placed', 2))


class ManualPaperTest(Base_):
    def test_paper_advice_fills_only_when_placed(self):
        u = self.user('paper', 'advise')
        self.held(u, 'NSE:S039-EQ', 7)
        self.gen()
        self.assertEqual({o.status for o in self.orders(u)}, {'advice'})
        buy = self.orders(u, side='BUY')[0]
        swing_orders.place_advice(self.db, u, buy.id, qty=3, now=at(self.day, '18:00'))
        self.store(self.D + 1)
        swing_orders.fill_paper(self.db)
        self.db.refresh(buy)
        self.assertEqual((buy.status, buy.filled_qty), ('filled', 3))              # the unplaced sell did not hold it
        self.assertEqual({o.status for o in self.orders(u) if o.id != buy.id}, {'advice'})


class AdoptionTest(Base_):
    setUp_live = T.LiveTest.setUp

    def setUp(self):
        self.setUp_live()
        self.u.settings.data = {'swing_exec_mode': 'advise', 'swing_share_pct': 100}; self.db.commit()
        self.fills = [
            {'order_id': 'H1', 'symbol': 'NSE:S010-EQ', 'side': 1, 'qty': 3, 'price': 100.0, 'product': 'CNC', 'tag': ''},
            {'order_id': 'H2', 'symbol': 'NSE:S010-EQ', 'side': 1, 'qty': 1, 'price': 104.0, 'product': 'CNC', 'tag': ''},
            {'order_id': 'A1', 'symbol': 'NSE:S011-EQ', 'side': 1, 'qty': 5, 'price': 50.0, 'product': 'CNC', 'tag': 'sw9'},
            {'order_id': 'I1', 'symbol': 'NSE:S012-EQ', 'side': 1, 'qty': 9, 'price': 50.0, 'product': 'INTRADAY', 'tag': ''},
            {'order_id': 'H3', 'symbol': 'NSE:S039-EQ', 'side': -1, 'qty': 2, 'price': 160.0, 'product': 'CNC', 'tag': ''}]
        from server import broker_orders as bo
        p = patch.object(bo, 'fetch_tradebook_fills', side_effect=lambda *a, **k: list(self.fills))
        p.start(); self.addCleanup(p.stop)

    def test_only_untagged_cnc_fills_are_offered_and_nothing_is_adopted_by_itself(self):
        now = at(self.fill, '12:00')
        got = swing_orders.adoptable(self.db, self.u, now)
        self.assertEqual([(x['symbol'], x['side'], x['qty'], x['avg']) for x in got],
                         [('NSE:S010-EQ', 'BUY', 4, 101.0), ('NSE:S039-EQ', 'SELL', 2, 160.0)])
        self.assertNotIn('NSE:S010-EQ', swing_orders.holdings(self.db, self.u.id, 'live'))

    def test_adopting_a_buy_and_a_sell(self):
        now = at(self.fill, '12:00')
        b = swing_orders.adopt(self.db, self.u, 'NSE:S010-EQ', 'BUY', now)
        self.assertEqual((b.status, b.filled_qty, b.fill_price, b.mode), ('filled', 4, 101.0, 'live'))
        self.assertGreater(b.cost, 0)
        self.assertEqual(swing_orders.holdings(self.db, self.u.id, 'live')['NSE:S010-EQ']['qty'], 4)
        s = swing_orders.adopt(self.db, self.u, 'NSE:S039-EQ', 'SELL', now)       # the owner sold 2 of the app's 7
        self.assertEqual(swing_orders.holdings(self.db, self.u.id, 'live')['NSE:S039-EQ']['qty'], 5)
        self.assertNotEqual(swing_orders.realized(self.db, self.u.id, 'live'), 0.0)
        with self.assertRaises(swing_orders.SwingError):                          # never twice
            swing_orders.adopt(self.db, self.u, 'NSE:S010-EQ', 'BUY', now)
        self.assertEqual([x['symbol'] for x in swing_orders.adoptable(self.db, self.u, now)], [])

    def test_adoption_only_in_manual_mode(self):
        self.u.settings.data = {'swing_exec_mode': 'auto', 'swing_share_pct': 100}; self.db.commit()
        with self.assertRaises(swing_orders.SwingError):
            swing_orders.adopt(self.db, self.u, 'NSE:S010-EQ', 'BUY', at(self.fill, '12:00'))


class LateBonusCreditTest(Base_):
    """Bonus shares reach the demat days after the ex-date: the gap is 'credit pending', not 'sold outside', and the
    credited rest of a holding the model has left is sold the next day instead of a month later."""
    setUp_live = T.LiveTest.setUp

    def setUp(self):
        self.setUp_live()
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        self.sym = self.out                                                      # S039: not in the model's list
        swing_orders.apply_corporate_actions(self.db, {self.sym: 0.5}, {}, self.day)   # 7 -> 14 in the ledger
        self.db.commit()
        swing._put(self.db, 'portfolio', {'holdings': [], 'pending': None})

    def test_gap_is_shown_as_credit_pending_not_sold_outside(self):
        self.broker = {self.sym: 7}                                               # bonus not credited yet
        with patch.object(swing_orders, '_now', return_value=at(self.fill, '10:00')), \
             patch('radar.utils.is_market_day', return_value=True):
            swing_orders.run_execution(self.db, now=at(self.fill, '09:20'))
            view = swing_orders.user_view(self.db, self.u)
        self.assertEqual(view['sold_outside'], [])
        self.assertEqual([x['symbol'] for x in view['credit_pending']], [self.sym])

    def test_the_credited_rest_is_sold_at_the_next_session(self):
        # the rebalance sold the 7 FYERS had; the ledger keeps the 7 bonus shares, credited later
        self.db.add(SwingOrder(user_id=self.u.id, day=self.day, fill_day=self.fill, symbol=self.sym, side='SELL', qty=7,
                               status='filled', mode='live', fill_price=80.0, filled_qty=7,
                               filled_at=datetime.utcnow() - timedelta(days=1)))
        self.db.commit()
        self.broker = {self.sym: 7}                                               # credited now
        nxt = self.dd[self.D + 2]
        with patch('radar.utils.is_market_day', return_value=True):
            swing_orders.run_execution(self.db, now=at(nxt, '09:20'))
            rest = self.db.query(SwingOrder).filter_by(user_id=self.u.id, day=nxt,
                                                       side=swing_orders.FOLLOW_UP_SELL).one()
            self.assertEqual((rest.qty, rest.status, rest.fill_day), (7, 'queued', nxt))
            swing_orders.run_execution(self.db, now=at(nxt, '09:23'))
        self.assertIn(('SELL', self.sym, 7, f'sw{rest.id}'), self.calls)


# ---------------------------------------------------------------------------------------------------------------
# round 3 (reviewer PROBE5-8)
# ---------------------------------------------------------------------------------------------------------------
class SameDayRowsTest(Base_):
    """A: rows that are not the rebalance's own (split restatement, adopted trades, follow-up sells) dated the decision
    day must neither stop that user's rebalance nor collide with it under the unique key."""

    def test_a_split_row_dated_the_decision_day(self):
        u = self.user('paper', 'auto')
        sym = 'NSE:S039-EQ'
        self.held(u, sym, 10, mode='paper', price=200.0)
        swing_orders.apply_corporate_actions(self.db, {sym: 0.5}, {}, self.day, {sym: self.day})
        self.db.commit()
        self.assertGreater(self.gen(), 0)
        self.assertIn((sym, 'SELL'), {(o.symbol, o.side) for o in self.orders(u)})

    def test_an_adopted_row_dated_the_decision_day_of_a_target_stock(self):
        u = self.user('live', 'advise')
        tgt = swing_orders._target(self.pf)[0]
        fills = [{'order_id': 'H1', 'symbol': tgt, 'side': 1, 'qty': 2, 'price': 100.0, 'product': 'CNC', 'tag': ''}]
        from server import broker_orders as bo
        with patch('server.order_engine._live_creds', return_value=('APP', 'TOK')), \
             patch.object(bo, 'fetch_tradebook_fills', return_value=fills), \
             patch.object(bo, 'fetch_delivery_holdings', return_value={}), \
             patch.object(bo, 'fetch_order_history', return_value={}):
            a = swing_orders.adopt(self.db, u, tgt, 'BUY', now=at(self.day, '12:00'))
            self.assertEqual(swing_orders.trade_side(a.side), 'BUY')
            made = self.gen()
        self.assertGreater(made, 0)                                              # the rebalance is still prepared
        self.assertEqual(swing_orders.holdings(self.db, u.id, 'live')[tgt]['qty'], 2)

    def test_a_legacy_adopted_shape_row_does_not_suppress_the_rebalance(self):
        u = self.user('paper', 'auto')                                          # reviewer PROBE7
        self.db.add(SwingOrder(user_id=u.id, day=self.day, fill_day=self.day, symbol='NSE:S030-EQ', side='BUY', qty=1,
                               status='filled', mode='paper', fill_price=100.0, filled_qty=1,
                               filled_at=datetime(2025, 12, 1), note='adopted from FYERS (picked by you)'))
        self.db.commit()
        self.assertGreater(self.gen(), 0)


class OwnerCancelAtCloseTest(Base_):
    """B: a 0-fill Canceled is the owner's cancel (FYERS has no who-cancelled field): never resent, one alert, and a
    one-tap Re-place. Only Expired (7), or still Pending after 15:32, is the day's expiry and is carried."""
    setUp, place, fill_all = T.LiveTest.setUp, T.LiveTest.place, T.LiveTest.fill_all

    def _book(self, sell, status, raw):
        return {sell.broker_order_id: {'status': status, 'raw_status': raw, 'traded_price': None,
                                       'tag': f'sw{sell.id}', 'filled_qty': 0}}

    def test_cancel_just_before_the_close_is_not_resent(self):
        from server import broker_orders as bo
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        with patch.object(bo, 'fetch_orderbook', return_value=self._book(sell, 'pending', 6)):
            swing_orders.sync_live(self.db, at(self.fill, '15:29'))
        with patch.object(bo, 'fetch_orderbook', return_value=self._book(sell, 'cancelled', 1)), \
             patch('server.notifications.notify_trade_alert') as alert:
            swing_orders.sync_live(self.db, at(self.fill, '15:32'))
            swing_orders.sync_live(self.db, at(self.fill, '15:35'))
        self.db.refresh(sell)
        self.assertEqual(sell.status, 'cancelled')
        self.assertEqual(alert.call_count, 1)
        self.calls.clear()
        swing_orders.place_queued_live(self.db, at(self.dd[self.D + 2], '09:25'))
        self.assertEqual(self.calls, [])

    def test_re_place_sends_it_again_on_the_owners_tap(self):
        from server import broker_orders as bo
        swing._put(self.db, 'portfolio', self.pf)                              # the decision it belongs to is current
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        with patch.object(bo, 'fetch_orderbook', return_value=self._book(sell, 'cancelled', 1)):
            swing_orders.sync_live(self.db, at(self.fill, '15:33'))
        self.calls.clear()
        o = swing_orders.replace_order(self.db, self.u, sell.id, now=at(self.dd[self.D + 2], '10:00'))
        self.assertEqual((o.status, len(self.calls)), ('placed', 1))
        with self.assertRaises(swing_orders.SwingError):                       # only once
            swing_orders.replace_order(self.db, self.u, sell.id, now=at(self.dd[self.D + 2], '10:01'))

    def test_expired_7_and_still_pending_are_carried(self):
        from server import broker_orders as bo
        for raw, st in ((7, 'cancelled'), (6, 'pending')):
            with self.subTest(raw=raw):
                self.setUp()
                self.place()
                sell = self.orders(self.u, side='SELL')[0]
                with patch.object(bo, 'fetch_orderbook', return_value=self._book(sell, st, raw)):
                    swing_orders.sync_live(self.db, at(self.fill, '15:33'))
                self.db.refresh(sell)
                self.assertEqual(sell.status, 'queued')


class FollowUpBackoffTest(Base_):
    """C: a follow-up sell of credited bonus shares that FYERS rejects is not re-queued every day."""
    setUp_live = T.LiveTest.setUp

    def setUp(self):
        self.setUp_live()
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        swing_orders.apply_corporate_actions(self.db, {self.out: 0.5}, {}, self.day)
        self.db.commit()
        swing._put(self.db, 'portfolio', {'holdings': [], 'pending': None})
        self.broker = {self.out: 14}

    def test_rejected_follow_up_backs_off(self):
        from server import broker_orders as bo
        self.place_effect = {self.out: bo.OrderError('RMS: eDIS authorisation required')}
        with patch('radar.utils.is_market_day', return_value=True), \
             patch('server.notifications.notify_trade_alert') as alert:
            for i in (2, 3, 4):
                d = self.dd[self.D + i]
                swing_orders.run_execution(self.db, now=at(d, '09:20'))
                swing_orders.run_execution(self.db, now=at(d, '09:23'))
        rows = self.db.query(SwingOrder).filter(SwingOrder.user_id == self.u.id,
                                                SwingOrder.side == swing_orders.FOLLOW_UP_SELL).all()
        self.assertEqual([o.status for o in rows], ['rejected'])
        self.assertEqual(alert.call_count, 1)


class AdoptSellCapTest(Base_):
    """D: adopting a hand SELL never sells more than the app holds (PROBE8)."""
    def test_sell_without_app_shares_is_not_offered_and_is_capped(self):
        from server import broker_orders as bo
        u = self.user('live', 'advise')
        self.held(u, 'NSE:S011-EQ', 3, mode='live')
        fills = [{'order_id': '9001', 'symbol': 'NSE:S010-EQ', 'side': -1, 'qty': 50, 'price': 300.0, 'product': 'CNC', 'tag': ''},
                 {'order_id': '9003', 'symbol': 'NSE:S011-EQ', 'side': -1, 'qty': 10, 'price': 300.0, 'product': 'CNC', 'tag': ''}]
        with patch('server.order_engine._live_creds', return_value=('APP', 'TOK')), \
             patch.object(bo, 'fetch_tradebook_fills', return_value=fills):
            got = swing_orders.adoptable(self.db, u, now=at(self.fill, '12:00'))
            self.assertEqual([(c['symbol'], c['qty']) for c in got], [('NSE:S011-EQ', 3)])
            with self.assertRaises(swing_orders.SwingError):
                swing_orders.adopt(self.db, u, 'NSE:S010-EQ', 'SELL', now=at(self.fill, '12:00'))
            o = swing_orders.adopt(self.db, u, 'NSE:S011-EQ', 'SELL', now=at(self.fill, '12:00'))
        self.assertEqual(o.filled_qty, 3)
        self.assertNotIn('NSE:S011-EQ', swing_orders.holdings(self.db, u.id, 'live'))


class TradebookTolerantTest(T.unittest.TestCase):
    """E: one unreadable trade-book row must not kill the adoption panel."""
    def test_bad_rows_are_skipped_when_not_strict(self):
        from server import broker_orders as bo

        class Fy:
            def tradebook(self):
                return {'s': 'ok', 'tradeBook': [
                    {'orderNumber': '1', 'symbol': 'NSE:A-EQ', 'side': 1, 'tradedQty': 2, 'tradePrice': 10.0,
                     'productType': 'CNC', 'orderTag': ''},
                    {'orderNumber': '2', 'symbol': 'NSE:B-EQ', 'side': 1, 'tradedQty': 'x', 'tradePrice': 10.0,
                     'productType': 'CNC', 'orderTag': ''}]}
        with patch.object(bo, '_model', return_value=Fy()):
            with self.assertRaises(bo.OrderError):
                bo.fetch_tradebook_fills('APPTB-1', 't')                        # the loss-limit caller stays strict
            rows = bo.fetch_tradebook_fills('APPTB-2', 't', strict=False)
        self.assertEqual([r['symbol'] for r in rows], ['NSE:A-EQ'])


class IntradayChargesTest(T.unittest.TestCase):
    """F: FYERS charges list - NSE IPFT ₹0.01/crore; GST 18 % on brokerage + exchange + clearing + SEBI + IPFT."""
    def test_rate_card(self):
        r = charges.DEFAULT_RATES
        self.assertEqual((r['ipft_per_cr'], r['exch_txn_pct']), (0.01, 0.0030699))
        c = charges.round_trip_charges(1e7, 1e7)                               # ₹1 crore each leg
        self.assertAlmostEqual(c['sebi'], 20.0, places=2)
        self.assertAlmostEqual(c['ipft'], 0.02, places=2)
        self.assertAlmostEqual(c['gst'], round(0.18 * (c['brokerage'] + c['exch_txn'] + c['sebi'] + c['ipft']), 2), places=1)


class ReplaceOnlyWhileCurrentTest(Base_):
    """Round 4 (reviewer PROBE10): Re-place only while the order's own rebalance is current, and never against the
    model's current list - and the Swing page only offers it where it would be accepted."""
    setUp_live = T.LiveTest.setUp

    def setUp(self):
        self.setUp_live()
        swing._put(self.db, 'portfolio', self.pf)                              # the current decision (day D)

    def _row(self, sym, side, day_i, status='expired'):
        o = SwingOrder(user_id=self.u.id, day=self.dd[day_i], fill_day=self.dd[day_i + 1], symbol=sym, side=side, qty=5,
                       status=status, mode='live', ref_price=100.0, error='Not placed by 15:00')
        self.db.add(o); self.db.commit()
        return o

    def test_an_old_rebalances_sell_of_a_stock_now_in_the_list_is_refused(self):
        tgt = swing_orders._target(self.pf)[0]
        self.held(self.u, tgt, 5, mode='live')
        self.broker[tgt] = 5
        old = self._row(tgt, 'SELL', self.D - 3)
        self.calls.clear()
        with self.assertRaises(swing_orders.SwingError) as e:
            swing_orders.replace_order(self.db, self.u, old.id, now=at(self.fill, '09:40'))
        self.assertIn('newer rebalance', str(e.exception))
        self.assertEqual(self.calls, [])
        with patch.object(swing_orders, '_now', return_value=at(self.fill, '10:00')):
            v = {o['id']: o for o in swing_orders.user_view(self.db, self.u)['orders']}
        self.assertFalse(v[old.id]['can_replace'])

    def test_a_current_sell_of_a_stock_in_the_list_and_a_buy_of_one_not_in_it_are_refused(self):
        tgt = swing_orders._target(self.pf)[0]
        out = self.out
        sell = [o for o in self.orders(self.u) if o.side == 'SELL'][0]
        sell.symbol = tgt; sell.status = 'expired'                               # (as if the list changed under it)
        buy = [o for o in self.orders(self.u) if o.side == 'BUY'][0]
        buy.symbol = 'NSE:S035-EQ'; buy.status = 'expired'
        self.db.commit()
        for o, word in ((sell, 'in the model'), (buy, 'no longer in the model')):
            with self.subTest(side=o.side), self.assertRaises(swing_orders.SwingError) as e:
                swing_orders.replace_order(self.db, self.u, o.id, now=at(self.fill, '10:00'))
            self.assertIn(word, str(e.exception))
        self.assertNotIn(out, swing_orders._target(self.pf))

    def test_too_many_sessions_after_the_decision_is_refused(self):
        sell = self.orders(self.u, side='SELL')[0]
        sell.status = 'expired'; self.db.commit()
        late = self.dd[self.D + swing.MAX_PENDING_TRIES + 1]
        with self.assertRaises(swing_orders.SwingError) as e:
            swing_orders.replace_order(self.db, self.u, sell.id, now=at(late, '10:00'))
        self.assertIn('sessions', str(e.exception))

    def test_a_current_order_is_still_re_placeable(self):
        sell = self.orders(self.u, side='SELL')[0]
        sell.status = 'expired'; self.db.commit()
        with patch.object(swing_orders, '_now', return_value=at(self.fill, '10:00')):
            v = {o['id']: o for o in swing_orders.user_view(self.db, self.u)['orders']}
        self.assertTrue(v[sell.id]['can_replace'])
        o = swing_orders.replace_order(self.db, self.u, sell.id, now=at(self.fill, '10:00'))
        self.assertEqual(o.status, 'placed')


class AlertWordingTest(Base_):
    setUp, place, fill_all = T.LiveTest.setUp, T.LiveTest.place, T.LiveTest.fill_all

    def test_alerts_never_show_raw_side_codes(self):
        o = SwingOrder(user_id=self.u.id, day=self.fill, fill_day=self.fill, symbol=self.out,
                       side=swing_orders.FOLLOW_UP_SELL, qty=3, status='unconfirmed', mode='live')
        self.db.add(o); self.db.commit()
        with patch('server.notifications.notify_trade_alert') as alert:
            swing_orders._alert_unconfirmed(self.db, o)
            swing_orders._reconcile_user(self.db, self.u.id, at(self.dd[self.D + 6], '10:00'))
        texts = [c.args[2] for c in alert.call_args_list]
        self.assertEqual(len(texts), 2)
        self.assertTrue(all('FSEL' not in t and 'SELL' in t for t in texts))
