"""Wave 2 — real-time order sync via the FYERS Order WebSocket. apply_order_event is the pure core:
an entry fill opens the position + places protective legs; a stop/target leg fill closes it (OCO) and
cancels the sibling. The live socket plumbing is a thin wrapper around this (needs a live smoke-test)."""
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

    def test_entry_fill_marks_open_but_poll_owns_legs(self):
        # The socket marks the fill fast; it must NOT place protective legs (the single-threaded REST
        # poll owns that, to avoid a two-session double-leg race). See apply_order_event's comment.
        o = self._order(status='pending', broker_order_id='B1')
        with patch('server.order_engine._place_protective_legs') as legs:
            changed = self._ev(o, {'id': 'B1', 'status': 2, 'tradedPrice': 101.0})
        self.db.refresh(o)
        self.assertTrue(changed)
        self.assertEqual((o.status, o.fill_price), ('open', 101.0))
        legs.assert_not_called()   # the poll places legs, never the socket thread

    def test_entry_cancelled(self):
        o = self._order(status='pending', broker_order_id='B1')
        self._ev(o, {'id': 'B1', 'status': 1})
        self.db.refresh(o); self.assertEqual(o.status, 'cancelled')

    def test_entry_rejected(self):
        o = self._order(status='pending', broker_order_id='B1')
        self._ev(o, {'id': 'B1', 'status': 5})
        self.db.refresh(o); self.assertEqual(o.status, 'rejected')

    def test_stop_leg_fill_closes_and_cancels_target(self):
        o = self._order(status='open', broker_order_id='B1', stop_order_id='S1', target_order_id='T1',
                        fill_price=100.0)
        with patch('server.broker_orders.cancel_live_order') as cancel:
            changed = self._ev(o, {'id': 'S1', 'status': 2, 'tradedPrice': 95.0})
        self.db.refresh(o)
        self.assertTrue(changed)
        self.assertEqual(o.status, 'closed')
        self.assertEqual(o.exit_reason, 'stop')
        cancel.assert_called_once_with('A', 'T', 'T1')   # OCO: the target sibling is cancelled

    def test_target_leg_fill_closes_and_cancels_stop(self):
        o = self._order(status='open', broker_order_id='B1', stop_order_id='S1', target_order_id='T1',
                        fill_price=100.0)
        with patch('server.broker_orders.cancel_live_order') as cancel:
            self._ev(o, {'id': 'T1', 'status': 2, 'tradedPrice': 110.0})
        self.db.refresh(o)
        self.assertEqual((o.status, o.exit_reason), ('closed', 'target'))
        cancel.assert_called_once_with('A', 'T', 'S1')

    def test_idempotent_on_already_open_entry(self):
        o = self._order(status='open', broker_order_id='B1')
        self.assertFalse(self._ev(o, {'id': 'B1', 'status': 2, 'tradedPrice': 101.0}))

    def test_unknown_order_id_noop(self):
        self._order(status='pending', broker_order_id='B1')
        self.assertFalse(self._ev(None, {'id': 'ZZ', 'status': 2}))


if __name__ == '__main__':
    unittest.main()
