"""Wave 2 — real-time order sync via the FYERS Order WebSocket. apply_order_event is the pure core. Since the
2026-12-18 audit (L-A2) the socket NEVER writes a row: an event for one of the user's orders only flags the user for
a sync on the engine's very next pass (the REST poll owns status, quantity and prices), and a full-size stop/target
leg fill also cancels its sibling at once (OCO). The live socket plumbing is a thin wrapper (needs a live smoke-test)."""
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.models import Base, Order, User
from server import order_ws


class ApplyOrderEventTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()
        from server import order_engine as oe
        oe._BOOK_URGENT.clear(); oe._OWN_CANCELS.clear(); oe._SOCKET_OCO.clear()

    def tearDown(self):
        self.db.close(); self.engine.dispose()

    def _order(self, **kw):
        base = dict(user_id=self.user.id, symbol='NSE:X-EQ', side='LONG', qty=10, entry=100.0,
                    stop=95.0, target=110.0, mode='live', source='auto')
        base.update(kw)
        o = Order(**base); self.db.add(o); self.db.commit()
        return o

    def _ev(self, o, event):
        return order_ws.apply_order_event(self.db, self.user, 'A', 'T', event)

    def _urgent(self):
        from server import order_engine as oe
        return self.user.id in oe._BOOK_URGENT

    def test_entry_fill_only_flags_the_user_for_the_next_poll(self):
        # The socket must not open the row (it would use the ROW's size and price, not what FYERS filled) and must
        # not place protective legs: the single-threaded REST poll owns both.
        o = self._order(status='pending', broker_order_id='B1')
        with patch('server.order_engine._place_protective_legs') as legs:
            changed = self._ev(o, {'id': 'B1', 'status': 2, 'tradedPrice': 101.0})
        self.db.refresh(o)
        self.assertTrue(changed)
        self.assertEqual((o.status, o.fill_price, o.filled_at), ('pending', None, None))
        self.assertTrue(self._urgent())
        legs.assert_not_called()

    def test_entry_cancelled_or_rejected_is_left_to_the_poll(self):
        for st in (1, 5):
            from server import order_engine as oe
            oe._BOOK_URGENT.clear()
            o = self._order(status='pending', broker_order_id=f'B{st}')
            self.assertTrue(self._ev(o, {'id': f'B{st}', 'status': st}))
            self.db.refresh(o)
            self.assertEqual(o.status, 'pending')
            self.assertTrue(self._urgent())

    def test_stop_leg_fill_cancels_target_and_leaves_the_close_to_the_poll(self):
        o = self._order(status='open', broker_order_id='B1', stop_order_id='S1', target_order_id='T1',
                        fill_price=100.0)
        with patch('server.broker_orders.cancel_live_order') as cancel:
            changed = self._ev(o, {'id': 'S1', 'status': 2, 'qty': 10, 'filledQty': 10, 'tradedPrice': 95.0})
        self.db.refresh(o)
        self.assertTrue(changed)
        self.assertEqual((o.status, o.exit_price, o.exit_reason), ('open', None, None))   # the poll books the real fill
        self.assertTrue(self._urgent())
        cancel.assert_called_once_with('A', 'T', 'T1')   # OCO: the target sibling is cancelled

    def test_target_leg_fill_cancels_stop_and_leaves_the_close_to_the_poll(self):
        o = self._order(status='open', broker_order_id='B1', stop_order_id='S1', target_order_id='T1',
                        fill_price=100.0)
        with patch('server.broker_orders.cancel_live_order') as cancel:
            self._ev(o, {'id': 'T1', 'status': 2, 'qty': 10, 'filledQty': 10, 'tradedPrice': 110.0})
        self.db.refresh(o)
        self.assertEqual((o.status, o.exit_reason), ('open', None))
        cancel.assert_called_once_with('A', 'T', 'S1')

    def test_leg_fill_of_another_size_cancels_nothing(self):
        o = self._order(status='open', broker_order_id='B1', stop_order_id='S1', target_order_id='T1',
                        fill_price=100.0)
        for ev in ({'id': 'S1', 'status': 2, 'qty': 6, 'filledQty': 6}, {'id': 'S1', 'status': 2},
                   {'id': 'S1', 'status': 2, 'qty': 10, 'filledQty': 4}):
            with patch('server.broker_orders.cancel_live_order') as cancel:
                self._ev(o, ev)
            cancel.assert_not_called()
        self.assertTrue(self._urgent())

    def test_idempotent_on_already_open_entry(self):
        o = self._order(status='open', broker_order_id='B1')
        self.assertFalse(self._ev(o, {'id': 'B1', 'status': 2, 'tradedPrice': 101.0}))

    def test_unknown_order_id_noop(self):
        self._order(status='pending', broker_order_id='B1')
        self.assertFalse(self._ev(None, {'id': 'ZZ', 'status': 2}))


if __name__ == '__main__':
    unittest.main()
