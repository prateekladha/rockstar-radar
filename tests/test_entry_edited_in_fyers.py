"""The owner changes a WORKING entry order in the FYERS app (2026-12-21: BHARTIARTL raised from 100 to 200, the app kept
showing 100). The row follows FYERS's quantity and price, and whatever fills always gets a stop for all of it."""
import unittest

from server import broker_orders as bo
from server import order_engine as oe
from tests.fake_fyers import CANCELLED, WORKING
from tests.test_one_book import OneBookTest


class EntryEditedInFyersTest(OneBookTest):
    def setUp(self):
        super().setUp()
        oe._PRICE_SEEN.clear()

    def working_entry(self, qty=100, entry=100.0, side='LONG', stop=95.0):
        o = oe._place_auto_order(self.db, self.user, symbol='X', side=side, qty=qty, entry=entry, stop=stop, target=None,
                                 order_type='limit', source='manual', margin_used=2000.0, note='t', sdata={}, cfg={},
                                 app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.qty), ('pending', qty))
        return r, self.fy.by_tag(f'rr{o.id}')[0]

    def stop_qty(self, o):
        return sum(x['qty'] - x['filledQty'] for x in self.fy.by_tag(f'rr{o.id}s') if x['status'] == WORKING)

    def test_a_raised_quantity_shows_after_two_reads_and_margin_follows(self):
        o, b = self.working_entry()
        self.fy.user_modify(b['id'], qty=200)
        self.sync()
        self.assertEqual(self.row(o).qty, 100)               # one read is not enough
        self.sync()
        r = self.row(o)
        self.assertEqual((r.qty, r.status, r.margin_used), (200, 'pending', 4000.0))
        self.assertIn('QTY CHANGED IN FYERS 100 to 200', r.note)

    def test_a_lowered_quantity_and_a_changed_price_follow_too(self):
        o, b = self.working_entry()
        self.fy.user_modify(b['id'], qty=40, limitPrice=99.5)
        self.passes(2)
        self.assertEqual((self.row(o).qty, self.row(o).entry), (40, 99.5))

    def test_one_stale_read_never_undoes_an_edit_made_in_our_app(self):
        o, b = self.working_entry()
        o.qty = 150; self.db.commit()                        # our app's edit is saved; this book read is older
        self.sync()
        self.assertEqual(self.row(o).qty, 150)
        self.fy.user_modify(b['id'], qty=150)
        self.passes(3)
        self.assertEqual(self.row(o).qty, 150)

    def test_filled_at_once_after_the_raise_the_stop_covers_all_of_it(self):
        o, b = self.working_entry()
        self.fy.user_modify(b['id'], qty=200)
        self.fy.fill(b['id'], 100.0)
        self.passes(2)
        self.assertEqual((self.row(o).status, self.row(o).qty, self.stop_qty(o)), ('open', 200, 200))

    def test_part_fills_of_a_raised_order_are_never_left_without_a_stop(self):
        for side, stop in (('LONG', 95.0), ('SHORT', 105.0)):
            for n in (40, 100, 120, 199):
                with self.subTest(side=side, filled=n):
                    self.tearDown(); self.setUp()
                    o, b = self.working_entry(side=side, stop=stop)
                    self.fy.user_modify(b['id'], qty=200)
                    self.fy.fill(b['id'], 100.0, qty=n)
                    self.passes(4)
                    r = self.row(o)
                    self.assertEqual((r.status, r.qty, self.stop_qty(o)), ('open', n, n))
                    self.assertEqual(abs(self.fy.net('NSE:X-EQ')), n)

    def test_lowered_to_or_below_what_had_already_filled_still_gets_its_stop(self):
        for new in (40, 30):
            with self.subTest(lowered_to=new):
                self.tearDown(); self.setUp()
                o, b = self.working_entry()
                self.fy.fill(b['id'], 100.0, qty=40)
                self.fy.user_modify(b['id'], qty=new)
                self.passes(4)
                r = self.row(o)
                self.assertEqual((r.status, r.qty, self.stop_qty(o)), ('open', 40, 40))

    def test_a_part_filled_entry_reported_rejected_is_still_a_position(self):
        o, _ = self.working_entry()
        self.assertTrue(oe._resolve_entry(o, {'status': 'rejected', 'filled_qty': 40, 'traded_price': 100.0}))
        self.assertEqual((o.status, o.qty), ('open', 40))

    def cancel_in_app(self, o, during):
        import asyncio
        from sqlalchemy.orm import sessionmaker
        from unittest.mock import patch
        from server.routers import trading
        web = sessionmaker(bind=self.engine, autoflush=False, future=True)()
        def cancel(*a, **k):
            during(); self.db.commit()                       # the engine's pass, while the web request waits on FYERS
        with patch.object(bo, 'cancel_live_order', side_effect=cancel), patch.object(oe, '_live_creds', return_value=('A', 'T')):
            try:
                return asyncio.run(trading.cancel_order(o.id, user=web.get(type(self.user), self.user.id), db=web))
            finally:
                web.close()

    def test_cancel_in_our_app_uses_the_size_the_engine_saved_meanwhile(self):
        o, b = self.working_entry()
        self.fy.user_modify(b['id'], qty=200)
        def engine():
            self.row(o).qty = 200
            self.fy.fill(b['id'], 100.0, qty=100)
            self.fy.orders[b['id']]['status'] = CANCELLED
        self.cancel_in_app(o, engine)
        self.assertEqual((self.row(o).status, self.row(o).qty), ('open', 100))

    def test_cancel_in_our_app_never_reopens_a_row_the_engine_already_moved_on(self):
        o, b = self.working_entry()
        def engine():
            self.fy.fill(b['id'], 100.0)
            r = self.row(o); r.status = 'open'; r.fill_price = 99.0
        self.cancel_in_app(o, engine)
        self.assertEqual((self.row(o).status, self.row(o).fill_price), ('open', 99.0))

    def test_an_untouched_order_is_left_exactly_as_it_was(self):
        o, _ = self.working_entry(entry=100.02)              # not on a tick: FYERS holds the rounded price
        note = o.note
        self.passes(3)
        self.assertEqual((self.row(o).qty, self.row(o).entry, self.row(o).note), (100, 100.02, note))

    def test_a_newer_orb_signal_never_replaces_an_order_changed_in_fyers(self):
        from types import SimpleNamespace as N
        row = lambda extra: N(side='LONG', entry=100.0, stop=95.0, note='t [sig 100.0/95.0]' + extra)
        self.assertIsNotNone(oe._orb_replaceable(row(''), 'LONG', 101.0, 96.0))
        self.assertIsNone(oe._orb_replaceable(row(' [QTY CHANGED IN FYERS 100 to 200]'), 'LONG', 101.0, 96.0))


del OneBookTest
if __name__ == '__main__':
    unittest.main()
