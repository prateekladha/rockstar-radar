"""Final review C (2026-12-19), failing first:
  1. a same-day Re-place reused the tag sw<id>; with its reply lost, sync matched the row to the OLD cancelled order
     (last row wins) -> the row showed 'cancelled' while the new order was pending at FYERS, and Re-place was offered
     again (a second real order). Every attempt now has its own tag (stored on the row); sync looks up the row's own
     tag and, should a tag appear twice, prefers the order that is still working.
  2. Place / Re-place before 09:20 on a fill day moved the order to the NEXT trading day: before the open of a trading
     day it is today's.
  3. Manual-mode ('advise') Telegram text: no 'Confirm ... or they expire'.
"""
import re
from unittest.mock import patch

from server import swing, swing_orders
from server.models import SwingOrder

from tests import test_swing_orders as T
from tests import test_swing_audit_fixes as A

at = T.at


class ReplaceTagTest(T.Base_):
    setUp, place = T.LiveTest.setUp, T.LiveTest.place
    _book = A.OwnerCancelAtCloseTest._book

    def _cancelled_then_replaced(self, lost=True):
        from server import broker_orders as bo
        swing._put(self.db, 'portfolio', self.pf)
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        self.old_id = sell.broker_order_id
        with patch.object(bo, 'fetch_orderbook', return_value=self._book(sell, 'cancelled', 1)):
            swing_orders.sync_live(self.db, at(self.fill, '10:00'))
        self.db.refresh(sell)
        self.assertEqual(sell.status, 'cancelled')
        self.calls.clear()
        if lost:
            self.place_effect[sell.symbol] = bo.BrokerUncertain('timeout')
        o = swing_orders.replace_order(self.db, self.u, sell.id, now=at(self.fill, '10:05'))
        return sell, o

    def test_each_attempt_has_its_own_fyers_safe_tag(self):
        sell, o = self._cancelled_then_replaced(lost=False)
        tag = self.calls[0][3]
        self.assertNotEqual(tag, f'sw{sell.id}')
        self.assertTrue(tag.startswith('sw') and re.fullmatch(r'[A-Za-z0-9]{1,30}', tag))
        self.assertEqual(o.tag, tag)

    def test_lost_reply_re_place_is_matched_to_the_new_order_whichever_row_comes_last(self):
        from server import broker_orders as bo
        for old_last in (True, False):
            with self.subTest(old_last=old_last):
                self.setUp()
                sell, o = self._cancelled_then_replaced()
                self.assertEqual((o.status, o.broker_order_id), ('placed', None))
                new_tag = self.calls[-1][3]
                rows = [('NEW1', {'status': 'pending', 'raw_status': 6, 'traded_price': None, 'tag': new_tag, 'filled_qty': 0}),
                        (self.old_id, {'status': 'cancelled', 'raw_status': 1, 'traded_price': None,
                                       'tag': f'sw{sell.id}', 'filled_qty': 0})]
                book = dict(rows if old_last else rows[::-1])
                with patch.object(bo, 'fetch_orderbook', return_value=book):
                    swing_orders.sync_live(self.db, at(self.fill, '10:08'))
                self.db.refresh(sell)
                self.assertEqual((sell.status, sell.broker_order_id), ('placed', 'NEW1'))
                self.assertTrue(swing_orders.replace_block(self.db, sell, at(self.fill, '10:09')))   # no 2nd Re-place

    def test_a_duplicated_tag_prefers_the_working_order(self):
        book = {'OLD': {'status': 'cancelled', 'tag': 'sw7'}, 'NEW': {'status': 'pending', 'tag': 'sw7'},
                'DONE': {'status': 'filled', 'tag': 'sw8'}, 'X': {'status': 'rejected', 'tag': 'sw8'}}
        for order in (list(book.items()), list(book.items())[::-1]):
            by_tag = swing_orders._tags_in_book(dict(order))
            self.assertEqual((by_tag['sw7'], by_tag['sw8']), ('NEW', 'DONE'))

    def test_the_first_attempt_keeps_the_plain_tag(self):
        self.place()
        o = self.orders(self.u, side='SELL')[0]
        self.assertEqual(self.calls[0][3], f'sw{o.id}')


class PreOpenPlaceTest(T.Base_):
    setUp_live, setUp = T.LiveTest.setUp, A.ManualModeTest.setUp

    def test_place_before_the_open_on_a_fill_day_is_for_today(self):
        buy = self.orders(self.u, side='BUY')[0]
        with patch('radar.utils.is_market_day', return_value=True):
            o = swing_orders.place_advice(self.db, self.u, buy.id, now=at(self.fill, '08:45'))
            self.assertEqual((o.status, o.fill_day), ('queued', self.fill))
            swing_orders.place_queued_live(self.db, at(self.fill, '09:25'))
        self.assertEqual(len(self.calls), 1)

    def test_place_after_the_session_is_still_the_next_day(self):
        buy = self.orders(self.u, side='BUY')[0]
        with patch('radar.utils.is_market_day', return_value=True):
            o = swing_orders.place_advice(self.db, self.u, buy.id, now=at(self.fill, '18:00'))
        self.assertEqual(o.fill_day, swing_orders.next_trading_day(self.fill))


class PreOpenReplaceTest(T.Base_):
    setUp, place = T.LiveTest.setUp, T.LiveTest.place
    _book = A.OwnerCancelAtCloseTest._book

    def test_re_place_before_the_open_is_for_today(self):
        from server import broker_orders as bo
        swing._put(self.db, 'portfolio', self.pf)
        self.place()
        sell = self.orders(self.u, side='SELL')[0]
        with patch.object(bo, 'fetch_orderbook', return_value=self._book(sell, 'cancelled', 1)):
            swing_orders.sync_live(self.db, at(self.fill, '15:33'))
        nxt = self.dd[self.D + 2]
        with patch('radar.utils.is_market_day', return_value=True):
            o = swing_orders.replace_order(self.db, self.u, sell.id, now=at(nxt, '08:50'))
        self.assertEqual((o.status, o.fill_day), ('queued', nxt))


class ManualTelegramTextTest(T.Base_):
    def test_manual_advice_text_says_place_or_skip_and_carries(self):
        from server import notifications
        text = notifications.swing_awaiting_text(3, '2026-01-01', True, 'advise')
        self.assertNotIn('Confirm', text)
        self.assertNotIn('expire', text)
        self.assertIn('Place or Skip', text)
        self.assertIn('5 sessions', text)

    def test_semi_text_is_unchanged(self):
        from server import notifications
        text = notifications.swing_awaiting_text(3, '2026-01-01', True, 'semi')
        self.assertIn('Confirm or skip them before 15:00 on 2026-01-01, or they expire', text)

    def test_generation_passes_the_mode(self):
        setUp_live = T.LiveTest.setUp
        setUp_live(self)
        self.db.query(SwingOrder).filter(SwingOrder.day == self.day).delete(); self.db.commit()
        self.u.settings.data = {'swing_exec_mode': 'advise', 'swing_share_pct': 100}; self.db.commit()
        with patch('server.notifications.notify_swing_awaiting') as ping:
            self.gen()
        self.assertTrue(ping.called)
        self.assertEqual(ping.call_args.kwargs.get('mode'), 'advise')
