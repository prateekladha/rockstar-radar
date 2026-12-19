"""End-to-end tests of the REAL-MONEY order path against a scriptable fake broker and a real (SQLite)
database session: entry -> fill -> protective legs -> exit, and the failure cases a broker produces.
Each test asserts on the BROKER's state (orders, net position) as well as the database row, because the
bugs that matter are the ones where the two disagree."""
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server import broker_orders as bo
from server import order_engine as oe
from server.models import Base, Order, User
from tests.fake_fyers import FakeFyers, WORKING

SYM = 'NSE:X-EQ'


class LiveE2E(unittest.TestCase):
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
        oe._ALERTED.clear(); oe._TRUE_PRICED.clear(); oe._STOP_LEG_REJECTS.clear(); oe._STOP_REJECT_AT.clear(); oe._STOP_WORKING_SINCE.clear(); oe._SOCKET_OCO.clear(); oe._FLAT_WAITS.clear(); oe._HAND_STOP_ROWS.clear(); oe._ENTRY_COOLDOWN.clear(); oe._STOP_PLACE_REFUSALS.clear(); oe._EXIT_REFUSED.clear()
        oe._OWN_CANCELS.clear(); oe._SWEEP_DIRTY.clear()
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
    def enter(self, side='LONG', qty=10, entry=100.0, stop=95.0, target=110.0):
        o = oe._place_auto_order(self.db, self.user, symbol='X', side=side, qty=qty, entry=entry, stop=stop,
                                 target=target, order_type='market', source='auto', margin_used=0.0,
                                 note='t', sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        return o

    def sync(self):
        """What tick() does for live rows: load this user's working rows and reconcile them."""
        rows = (self.db.query(Order).filter(Order.user_id == self.user.id, Order.mode == 'live',
                                            Order.status.in_(('pending', 'open'))).all())
        if rows:
            oe._sync_live(self.db, self.user, rows)
            self.db.commit()

    def row(self, o):
        self.db.expire_all()
        return self.db.get(Order, o.id)

    # ---- tests -----------------------------------------------------------------------------------------
    def test_entry_fill_legs_target_exit(self):
        o = self.enter()
        entry = self.fy.by_tag(f'rr{o.id}')
        self.assertEqual(len(entry), 1)
        self.assertEqual((entry[0]['side'], entry[0]['qty'], entry[0]['productType']), (1, 10, 'INTRADAY'))
        self.fy.fill(entry[0]['id'], 100.0)
        self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.fill_price), ('open', 100.0))
        stop, tgt = self.fy.by_tag(f'rr{o.id}s'), self.fy.by_tag(f'rr{o.id}t')
        self.assertEqual((len(stop), len(tgt)), (1, 1))
        self.assertEqual((stop[0]['type'], stop[0]['side'], stop[0]['stopPrice'], stop[0]['qty']), (3, -1, 95.0, 10))
        self.assertEqual((tgt[0]['type'], tgt[0]['side'], tgt[0]['limitPrice']), (1, -1, 110.0))
        self.fy.fill(tgt[0]['id'], 110.0)
        self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason, r.exit_price), ('closed', 'target', 110.0))
        self.assertEqual(self.fy.net(SYM), 0)          # broker is flat
        self.assertEqual(self.fy.working(), [])        # and nothing is left working (stop was cancelled)

    def test_entry_reply_lost_places_exactly_one_order_and_is_adopted(self):
        self.fy.fail_next = ['reply_lost']
        o = self.enter()
        r = self.row(o)
        self.assertEqual((r.status, r.broker_order_id), ('pending', None))   # NOT rejected, NOT resent
        self.assertEqual(self.fy.place_calls, 1)
        self.assertEqual(len(self.fy.by_tag(f'rr{o.id}')), 1)
        self.sync()                                                           # the user's ONLY live row
        r = self.row(o)
        self.assertEqual(r.broker_order_id, self.fy.by_tag(f'rr{o.id}')[0]['id'])
        self.fy.fill(r.broker_order_id, 100.0)
        self.sync()
        self.assertEqual(self.row(o).status, 'open')
        self.assertEqual(len(self.fy.by_tag(f'rr{o.id}s')), 1)                # protected

    def test_entry_that_never_arrived_expires_instead_of_hanging(self):
        self.fy.fail_next = ['never_arrives']
        o = self.enter()
        self.assertEqual(self.row(o).status, 'pending')
        self.sync()
        self.assertEqual(self.row(o).status, 'pending')                       # inside the grace period
        r = self.row(o); r.exit_sent_at = datetime.utcnow() - timedelta(seconds=oe._UNCONFIRMED_GRACE_SECONDS + 5)
        self.db.commit()
        self.sync()
        self.assertEqual(self.row(o).status, 'rejected')
        self.assertEqual(self.fy.orders, {})                                  # nothing was ever placed

    def test_broker_rejection_is_recorded_as_rejected(self):
        self.fy.fail_next = ['reject']
        o = self.enter()
        self.assertEqual(self.row(o).status, 'rejected')

    def test_stop_leg_reply_lost_does_not_stack_a_second_stop(self):
        o = self.enter()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
        self.fy.fail_next = ['reply_lost']            # the stop leg is accepted, the reply is lost
        self.sync()
        r = self.row(o)
        self.assertIsNone(r.stop_order_id)
        self.assertIsNotNone(r.target_order_id)       # the target was still attempted
        self.sync()                                   # next pass finds the stop by its tag
        r = self.row(o)
        stops = self.fy.by_tag(f'rr{o.id}s')
        self.assertEqual(len(stops), 1)
        self.assertEqual(r.stop_order_id, stops[0]['id'])
        self.assertEqual(len([w for w in self.fy.working() if w['type'] == 3]), 1)

    def test_failed_target_leg_is_retried(self):
        o = self.enter()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
        self.fy.fail_next = [None, 'reject']          # stop ok, target rejected
        self.sync()
        r = self.row(o)
        self.assertIsNotNone(r.stop_order_id); self.assertIsNone(r.target_order_id)
        self.sync()
        self.assertIsNotNone(self.row(o).target_order_id)

    def test_short_position_legs_are_buys(self):
        o = self.enter(side='SHORT', stop=105.0, target=90.0)
        e = self.fy.by_tag(f'rr{o.id}')[0]
        self.assertEqual(e['side'], -1)
        self.fy.fill(e['id'], 100.0)
        self.sync()
        stop, tgt = self.fy.by_tag(f'rr{o.id}s')[0], self.fy.by_tag(f'rr{o.id}t')[0]
        self.assertEqual((stop['side'], stop['stopPrice'], tgt['side'], tgt['limitPrice']), (1, 105.0, 1, 90.0))
        self.assertEqual({w['status'] for w in self.fy.working()}, {WORKING})

    # ---- exit side ------------------------------------------------------------------------------------
    def open_pos(self, side='LONG', qty=10, stop=95.0, target=110.0):
        """A filled, protected live position whose fill is old enough for position reads to be trusted."""
        o = self.enter(side=side, qty=qty, stop=stop, target=target)
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
        self.sync()
        r = self.row(o); r.filled_at = datetime.utcnow() - timedelta(seconds=120); self.db.commit()
        return o

    def exit(self, o, reason='square_off'):
        return oe._exit_live(self.db, self.user, 'A', 'T', self.row(o), reason)

    def exits(self, o):
        """Every exit order ever sent for this position (each attempt has its own tag rr<id>x<n>)."""
        return [x for x in self.fy.orders.values() if x['orderTag'].startswith(f'1:rr{o.id}x')]

    def _swing_cnc(self, side, qty):
        """A same-day swing DELIVERY order of the same stock (server/swing_orders.py), filled at the broker."""
        oid = bo.place_delivery_order('A', 'T', symbol=SYM, side=side, qty=qty, order_tag='sw1')
        self.fy.fill(oid, 100.0)

    def test_square_off_ignores_a_same_day_swing_cnc_sell_of_the_same_stock(self):
        o = self.open_pos()
        self._swing_cnc('SELL', 10)                              # CNC row netQty -10, listed after the intraday row
        self.assertTrue(self.exit(o))
        x = self.exits(o)
        self.assertEqual((len(x), x[0]['qty'], x[0]['productType']), (1, 10, 'INTRADAY'))   # not "EXIT NOT SENT"

    def test_square_off_size_ignores_a_same_day_swing_cnc_buy(self):
        o = self.open_pos()
        self._swing_cnc('BUY', 5)                                # CNC row netQty +5
        self.assertTrue(self.exit(o))
        self.assertEqual(self.exits(o)[0]['qty'], 10)            # the whole intraday position, not 5

    def test_exit_cancels_legs_then_closes_only_on_the_broker_fill(self):
        o = self.open_pos()
        self.assertTrue(self.exit(o))
        r = self.row(o)
        self.assertEqual(r.status, 'open')                       # NOT closed yet: no fill seen
        self.assertTrue(r.public()['closing'])
        x = self.exits(o)
        self.assertEqual((len(x), x[0]['type'], x[0]['side'], x[0]['qty']), (1, 2, -1, 10))
        self.assertEqual(self.fy.working(), [x[0]])              # both legs were cancelled first
        self.fy.fill(x[0]['id'], 97.5)
        self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason, r.exit_price, r.pnl), ('closed', 'square_off', 97.5, -25.0))
        self.assertEqual(self.fy.net(SYM), 0)
        self.assertEqual(self.fy.working(), [])

    def test_exit_is_never_sent_twice(self):
        o = self.open_pos()
        self.exit(o); self.exit(o); self.exit(o, 'killswitch')
        self.assertEqual(len(self.exits(o)), 1)

    def test_exit_reply_lost_is_found_by_tag_not_resent(self):
        o = self.open_pos()
        self.fy.fail_next = ['reply_lost']
        self.assertTrue(self.exit(o))
        self.assertEqual(self.row(o).exit_order_id, '?')
        self.exit(o)                                             # next pass: must not send another
        self.assertEqual(len(self.exits(o)), 1)
        self.sync()
        self.assertEqual(self.row(o).exit_order_id, self.exits(o)[0]['id'])
        self.fy.fill(self.exits(o)[0]['id'], 101.0)
        self.sync()
        self.assertEqual((self.row(o).status, self.fy.net(SYM)), ('closed', 0))

    def test_stop_filled_just_before_the_exit_sends_no_exit_order(self):
        o = self.open_pos()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}s')[0]['id'], 95.0)   # stop hits, app has not synced yet
        self.assertTrue(self.exit(o))
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason, r.exit_price), ('closed', 'stop', 95.0))
        self.assertEqual(self.exits(o), [])                      # a second sell would have opened a short
        self.assertEqual(self.fy.net(SYM), 0)
        self.assertEqual(self.fy.working(), [])

    def test_position_already_flat_at_broker_sends_no_exit_order(self):
        o = self.open_pos()
        self.fy.place_order({'symbol': SYM, 'qty': 10, 'type': 2, 'side': -1, 'productType': 'INTRADAY'})
        self.fy.fill('1004', 99.0)                               # user closed it in the FYERS app
        self.assertTrue(self.exit(o, 'manual'))
        self.assertEqual(self.row(o).status, 'closed')
        self.assertEqual(self.exits(o), [])
        self.assertEqual(self.fy.net(SYM), 0)

    def test_exit_refused_keeps_position_open_restores_stop_and_alerts(self):
        o = self.open_pos()
        self.fy.fail_next = ['reject']
        with patch('server.notifications.notify_trade_alert') as alert:
            self.assertFalse(self.exit(o))
        alert.assert_called_once()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_order_id, r.stop_order_id), ('open', None, None))
        self.sync()                                              # protection goes back on
        stops = [w for w in self.fy.working() if w['type'] == 3]
        self.assertEqual((len(stops), stops[0]['qty']), (1, 10))
        self.assertEqual(self.row(o).stop_order_id, stops[0]['id'])

    def test_exit_rejected_after_acceptance_reopens_and_reprotects(self):
        o = self.open_pos()
        self.exit(o)
        self.fy.reject_later(self.exits(o)[0]['id'])
        with patch('server.notifications.notify_trade_alert') as alert:
            self.sync(); self.sync()
        alert.assert_called_once()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_order_id, r.exit_reason), ('open', None, None))
        self.assertEqual(len([w for w in self.fy.working() if w['type'] == 3]), 1)

    def test_kill_switch_books_the_real_loss_so_it_stays_tripped(self):
        o = self.open_pos()
        self.assertEqual(oe._flatten_user_live(self.db, self.user, 'daily loss'), 1)
        self.assertEqual(self.row(o).status, 'open')
        self.fy.fill(self.exits(o)[0]['id'], 92.0)
        self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason, r.pnl), ('closed', 'killswitch', -80.0))
        self.assertEqual(oe._day_pnl(self.db, self.user, {}), -80.0)   # the loss is still on the books

    def test_flatten_of_an_entry_that_filled_first_ends_flat_not_orphaned(self):
        o = self.enter()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)   # fills before the cancel lands
        oe._flatten_user_live(self.db, self.user, 'daily loss')      # cancel is refused by the broker
        self.assertEqual(self.row(o).status, 'pending')              # not blindly marked cancelled
        self.sync()
        self.assertEqual(self.row(o).status, 'open')
        self.assertEqual(len([w for w in self.fy.working() if w['type'] == 3]), 1)   # protected meanwhile
        oe._flatten_user_live(self.db, self.user, 'daily loss')
        self.fy.fill(self.exits(o)[0]['id'], 99.0)
        self.sync()
        self.assertEqual((self.row(o).status, self.fy.net(SYM), self.fy.working()), ('closed', 0, []))

    def test_part_filled_entry_becomes_a_protected_position_of_the_filled_size(self):
        o = self.enter()
        e = self.fy.by_tag(f'rr{o.id}')[0]
        self.fy.fill(e['id'], 100.0, qty=4)
        self.sync()                                                  # first sight of the part fill: cancel the rest
        self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.qty), ('open', 4))
        stop = self.fy.by_tag(f'rr{o.id}s')[0]
        self.assertEqual((stop['qty'], stop['status']), (4, WORKING))
        self.assertEqual(self.fy.net(SYM), 4)

    def test_part_filled_target_shrinks_the_stop(self):
        o = self.open_pos()
        tgt, stop = self.fy.by_tag(f'rr{o.id}t')[0], self.fy.by_tag(f'rr{o.id}s')[0]
        self.fy.fill(tgt['id'], 110.0, qty=4)
        self.sync()
        self.assertEqual(stop['qty'], 6)                             # else a stop-out would sell 10 and go short 4
        self.fy.fill(stop['id'], 95.0)
        self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_reason, r.pnl), ('closed', 'stop', 10.0))   # 4 x +10, 6 x -5
        self.assertEqual((self.fy.net(SYM), self.fy.working()), (0, []))

    def test_stop_rejected_after_acceptance_is_replaced_then_position_exited(self):
        o = self.open_pos()
        with patch('server.notifications.notify_trade_alert') as alert:
            # (review 2026-12-18: 5 rejections within 30 minutes - a re-placed stop seen working resets the count only
            # after working for 5 minutes; tests/test_live_audit_fixes.py covers the window and the reset)
            for i in range(oe._STOP_REJECTS_TO_EXIT):
                working_stop = [w for w in self.fy.working() if w['type'] == 3]
                self.assertEqual(len(working_stop), 1, f'round {i}: exactly one stop must be working')
                self.fy.reject_later(working_stop[0]['id'])
                self.sync()                                          # detects, and (until the limit) re-places
                self.sync()
        self.assertGreaterEqual(alert.call_count, 2)
        self.assertEqual(len(self.exits(o)), 1)                      # gave up on the stop: market exit
        self.fy.fill(self.exits(o)[0]['id'], 98.0)
        self.sync()
        self.assertEqual((self.row(o).status, self.row(o).exit_reason, self.fy.net(SYM)), ('closed', 'stop_fail', 0))

    def test_stop_refused_at_placement_exits_the_position(self):
        o = self.enter()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
        self.fy.fail_next = ['reject', None, 'reject', 'reject']   # stop refused every pass; target accepted once
        for _ in range(oe._MAX_STOP_LEG_REJECTS):
            self.sync()
        self.assertEqual(len(self.exits(o)), 1)
        self.assertEqual([w for w in self.fy.working() if w['type'] != 2], [])   # target cancelled first
        self.fy.fill(self.exits(o)[0]['id'], 99.0)
        self.sync()
        self.assertEqual((self.row(o).status, self.row(o).exit_reason, self.fy.net(SYM)), ('closed', 'stop_fail', 0))

    def test_sdk_client_gets_the_bare_token(self):
        import sys, types
        seen = {}
        fake = types.SimpleNamespace(FyersModel=lambda **kw: seen.update(kw) or object())
        self._patches[0].stop()
        try:
            with patch.dict(sys.modules, {'fyers_apiv3': types.SimpleNamespace(fyersModel=fake),
                                          'fyers_apiv3.fyersModel': fake}):
                bo._model('APP-100', 'TOKEN')
        finally:
            self._patches[0].start()
        self.assertEqual((seen['client_id'], seen['token']), ('APP-100', 'TOKEN'))   # NOT "APP-100:TOKEN"

    def test_square_off_pass_exits_at_cutoff_and_alerts_without_login(self):
        from radar.utils import IST
        o = self.open_pos()
        at = datetime.now(IST).replace(hour=15, minute=20)
        with patch('radar.utils.now_ist', return_value=at), patch.object(oe.scanners, 'radar_state', return_value={}), \
             patch('radar.utils.load_config', return_value={'square_off_time': '15:00'}):
            with patch.object(oe, '_live_creds', return_value=(None, None)), \
                 patch('server.notifications.notify_trade_alert') as alert:
                oe._square_off_live(self.db)
            alert.assert_called_once()
            self.assertEqual(self.exits(o), [])
            oe._square_off_live(self.db)
            oe._square_off_live(self.db)
        self.assertEqual(len(self.exits(o)), 1)
        self.fy.fill(self.exits(o)[0]['id'], 103.0)
        self.sync()
        self.assertEqual((self.row(o).status, self.row(o).exit_reason, self.row(o).pnl), ('closed', 'square_off', 30.0))

    def test_entry_code_crashing_does_not_stop_stops_and_exits(self):
        o = self.enter()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
        with patch.object(oe, '_auto_trade', side_effect=RuntimeError('boom')), \
             patch.object(oe, '_auto_trade_smc', return_value=0), \
             patch.object(oe, '_square_off_paper', return_value=0), patch.object(oe, '_square_off_live', return_value=0), \
             patch.object(oe, '_square_off_sim', return_value=0):
            oe._auto_trade.__name__ = '_auto_trade'
            oe.tick(self.db, live_sync=False)                        # unsettled entry forces a sync anyway
        self.assertEqual(self.row(o).status, 'open')
        self.assertEqual(len(self.fy.by_tag(f'rr{o.id}s')), 1)

    def test_unconfirmed_semi_ticket_expires(self):
        o = Order(user_id=self.user.id, symbol='X', side='LONG', qty=1, entry=100, stop=95, status='awaiting',
                  mode='live', source='auto', created_at=datetime.utcnow() - timedelta(days=1))
        self.db.add(o); self.db.commit()
        oe._expire_awaiting(self.db)
        self.assertEqual(self.row(o).status, 'cancelled')

    # ---- failure scenarios found in the independent review ---------------------------------------------
    def run_tick(self):
        """One real engine pass, with the entry scanners and the time-based square-offs switched off."""
        with patch.object(oe, '_auto_trade', return_value=0), patch.object(oe, '_auto_trade_smc', return_value=0), \
             patch.object(oe, '_square_off_paper', return_value=0), patch.object(oe, '_square_off_live', return_value=0), \
             patch.object(oe, '_square_off_sim', return_value=0), patch.object(oe, '_price_map', return_value={}):
            oe.tick(self.db, live_sync=True)

    def test_exit_waits_when_a_leg_cancel_fails_and_never_orphans_the_stop(self):
        o = self.open_pos()
        self.fy.fail_cancels = 2                         # both leg cancels fail; the legs are still working
        self.assertTrue(self.exit(o))                    # the exit is WANTED, but...
        r = self.row(o)
        self.assertEqual(self.exits(o), [])              # ...no market exit while a stop could still fire
        self.assertEqual((r.status, r.exit_order_id), ('open', oe._EXIT_WANTED))
        self.assertIsNotNone(r.stop_order_id)            # still tracked, not forgotten
        self.sync()                                      # next pass: cancels succeed, exit goes
        self.assertEqual(len(self.exits(o)), 1)
        self.fy.fill(self.exits(o)[0]['id'], 99.0)
        self.sync()
        self.assertEqual((self.row(o).status, self.fy.net(SYM), self.fy.working()), ('closed', 0, []))

    def test_exit_converges_when_cancels_show_up_late_and_no_stop_is_replaced(self):
        o = self.open_pos()
        self.fy.cancel_lag_reads = 2                     # FYERS accepts the cancel; the book shows it later
        self.exit(o)
        placed_before = self.fy.place_calls
        for _ in range(4):
            self.sync()
        self.assertEqual(len(self.exits(o)), 1)          # the exit did go out
        self.assertEqual(self.fy.place_calls, placed_before + 1)   # and no stop was re-placed in between
        self.fy.fill(self.exits(o)[0]['id'], 99.0)
        self.sync()
        self.assertEqual((self.row(o).status, self.fy.net(SYM), self.fy.working()), ('closed', 0, []))

    def test_exit_cancels_a_stop_known_only_by_its_tag(self):
        o = self.enter()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
        self.fy.fail_next = ['reply_lost']               # stop accepted, reply lost: the row has no stop id yet
        self.sync()
        r = self.row(o); r.filled_at = datetime.utcnow() - timedelta(seconds=120); self.db.commit()
        self.assertIsNone(self.row(o).stop_order_id)
        self.exit(o, 'manual')
        self.fy.fill(self.exits(o)[0]['id'], 99.0)
        self.sync()
        self.assertEqual((self.row(o).status, self.fy.net(SYM), self.fy.working()), ('closed', 0, []))

    def test_empty_positions_reply_does_not_close_a_position_opened_today(self):
        o = self.open_pos()
        self.fy.empty_positions = True                   # "ok" with an empty list, while we hold 10 shares
        self.sync()
        r = self.row(o)
        self.assertEqual(r.status, 'open')
        self.assertEqual(len([w for w in self.fy.working() if w['type'] == 3]), 1)   # stop untouched
        self.exit(o)                                     # an exit then sells what we hold, not nothing
        self.assertEqual((len(self.exits(o)), self.exits(o)[0]['qty']), (1, 10))

    def test_unconfirmed_exit_that_never_arrived_is_retried_once_not_twice(self):
        o = self.open_pos()
        self.fy.fail_next = ['never_arrives']
        self.exit(o)
        self.assertEqual((self.row(o).exit_order_id, self.exits(o)), (oe._EXIT_UNCONFIRMED, []))
        self.sync()
        self.assertEqual(self.exits(o), [])              # inside the grace: nothing re-sent
        r = self.row(o); r.exit_sent_at = datetime.utcnow() - timedelta(seconds=oe._UNCONFIRMED_GRACE_SECONDS + 5)
        self.db.commit()
        self.sync(); self.sync(); self.sync()
        self.assertEqual(len(self.exits(o)), 1)

    def test_paper_loss_never_flattens_live_positions_of_a_paper_user(self):
        o = self.open_pos()
        self.user.trading_mode = 'paper'; self.db.commit()
        self.db.add(Order(user_id=self.user.id, symbol='Y', side='LONG', qty=1, entry=100, status='closed',
                          mode='paper', sim=0, source='auto', pnl=-999999, closed_at=datetime.utcnow()))
        self.db.commit()
        with patch.object(oe, '_price_map', return_value={}):
            oe._loss_guard(self.db, {'capital_inr': 196000, 'daily_max_loss_pct': 3})
        self.assertEqual(self.exits(o), [])

    def test_exit_capped_by_a_smaller_broker_position_still_closes_the_row(self):
        o = self.open_pos()
        self.fy.place_order({'symbol': SYM, 'qty': 4, 'type': 2, 'side': -1, 'productType': 'INTRADAY'})
        self.fy.fill(str(1000 + self.fy.seq), 101.0)     # 4 of the 10 shares were sold in the FYERS app
        self.exit(o)
        x = self.exits(o)
        self.assertEqual(x[0]['qty'], 6)                 # only what the broker actually holds
        self.fy.fill(x[0]['id'], 99.0)
        self.sync(); self.sync()
        r = self.row(o)
        self.assertEqual((r.status, self.fy.net(SYM), self.fy.working()), ('closed', 0, []))

    def test_refused_exit_backs_off_instead_of_churning_stops(self):
        o = self.open_pos()
        placed = self.fy.place_calls
        for _ in range(5):                               # the broker refuses the exit; square-off keeps asking
            self.fy.fail_next = ['reject'] if not self.row(o).exit_order_id else []
            self.exit(o)
            self.fy.fail_next = []
            self.sync()
        self.assertLessEqual(self.fy.place_calls - placed, 3)    # one refused exit + the stop/target put back
        self.assertEqual(len([w for w in self.fy.working() if w['type'] == 3]), 1)

    def test_loss_guard_cancels_a_working_entry_when_nothing_else_is_open(self):
        o = self.enter()                                 # a live entry still working, no open position
        self.db.add(Order(user_id=self.user.id, symbol='Y', side='LONG', qty=1, entry=100, status='closed',
                          mode='live', sim=0, source='auto', pnl=-999999, closed_at=datetime.utcnow()))
        self.db.commit()
        with patch.object(oe, '_price_map', return_value={}):
            oe._loss_guard(self.db, {'capital_inr': 196000, 'daily_max_loss_pct': 3})
        self.assertEqual(self.fy.working(), [])          # cancelled at the broker
        self.sync()
        self.assertEqual(self.row(o).status, 'cancelled')

    def test_retry_after_a_rejected_exit_cannot_double_send(self):
        # Attempt 1 is accepted, then rejected by the broker. The retry's reply is lost and the order is slow to
        # appear. The old rejected order must not be mistaken for the retry (which would send a third).
        o = self.open_pos()
        self.exit(o)
        self.fy.reject_later(self.exits(o)[0]['id'])
        self.sync(); self.sync()                         # attempt 1 resolved, stop put back
        oe._EXIT_REFUSED.clear()
        self.fy.fail_next = ['reply_lost']; self.fy.hide_new_for_reads = 3
        self.exit(o)                                     # attempt 2: accepted, reply lost, not listed yet
        self.fy.hide_new_for_reads = 0
        for _ in range(4):
            self.sync()
        live = [x for x in self.exits(o) if x['status'] == WORKING]
        self.assertEqual(len(live), 1)                   # exactly one live exit, never two
        self.assertEqual(len({x['orderTag'] for x in self.exits(o)}), len(self.exits(o)))   # each has its own tag
        self.fy.fill(live[0]['id'], 99.0)
        self.sync()
        self.assertEqual((self.row(o).status, self.fy.net(SYM), self.fy.working()), ('closed', 0, []))

    def test_booked_part_exit_is_not_adopted_again_by_the_next_attempt(self):
        o = self.open_pos()
        self.fy.place_order({'symbol': SYM, 'qty': 4, 'type': 2, 'side': -1, 'productType': 'INTRADAY'})
        self.fy.fill(str(1000 + self.fy.seq), 101.0)     # 4 of 10 sold outside the app
        self.exit(o)
        self.fy.fill(self.exits(o)[0]['id'], 99.0)       # exit of 6 fills
        with patch.object(oe, '_alert') as alert, \
             patch('server.broker_orders.fetch_positions', side_effect=bo.OrderError('positions down')):
            self.sync()                                  # books the 6; positions unreadable, so the row stays open
            self.assertEqual(self.row(o).status, 'open')
            oe._EXIT_REFUSED.clear()
            self.exit(o)                                 # square-off asks again
            self.sync()
        self.assertFalse([c for c in alert.call_args_list if c.args[3] == 'overfill'])   # no false overfill alarm

    def test_late_landing_earlier_exit_attempt_is_caught_as_an_overfill(self):
        o = self.open_pos()
        self.fy.fail_next = ['reply_lost']; self.fy.hide_new_for_reads = 99
        self.exit(o)                                     # attempt 1: accepted, reply lost, invisible
        self.fy.hide_new_for_reads = 0
        r = self.row(o); r.exit_sent_at = datetime.utcnow() - timedelta(seconds=oe._UNCONFIRMED_GRACE_SECONDS + 5)
        self.db.commit()
        self.sync(); self.sync()                         # grace over -> attempt 2 is sent
        second = [x for x in self.exits(o) if not self.fy._hidden.get(x['id'])][0]
        self.fy.fill(second['id'], 99.0)
        self.sync()
        self.assertEqual(self.row(o).status, 'closed')
        first = [x for x in self.exits(o) if x['id'] != second['id']][0]
        self.fy._hidden.clear(); self.fy.fill(first['id'], 99.0)     # attempt 1 lands late and fills too
        with patch('server.notifications.notify_trade_alert') as alert:
            self.run_tick()                              # the closed-row sweep sees 20 sold against 10
        self.assertEqual(self.fy.net(SYM), -10)
        alert.assert_called_once()
        self.assertIn('OVERFILL 20/10', self.row(o).note)

    def test_broker_side_close_books_the_brokers_own_average_price(self):
        o = self.open_pos()
        self.fy.ltp[SYM] = 104.0
        for bid in [w['id'] for w in self.fy.working()]:
            self.fy.cancel_order({'id': bid})
        self.fy.place_order({'symbol': SYM, 'qty': 10, 'type': 2, 'side': -1, 'productType': 'INTRADAY'})
        self.fy.fill(str(1000 + self.fy.seq), 97.25)     # FYERS squared it off at 97.25; last price moved to 104
        self.sync(); self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.exit_price, r.pnl), ('closed', 97.25, -27.5))

    def test_position_closed_on_an_earlier_day_is_flagged_price_unknown(self):
        o = self.open_pos()
        self.fy.orders.clear()
        with patch('server.notifications.notify_trade_alert') as alert:
            self.sync()
        self.assertEqual(self.row(o).status, 'closed')
        self.assertIn('EXIT PRICE UNKNOWN', self.row(o).note)
        alert.assert_called_once()

    def test_entry_not_sent_because_the_broker_is_unavailable_leaves_no_row_and_no_cooldown(self):
        with patch.object(bo, 'place_live_order', side_effect=bo.BrokerUnavailable('circuit open')):
            self.assertIsNone(oe._place_auto_order(
                self.db, self.user, symbol='X', side='LONG', qty=10, entry=100.0, stop=95.0, target=None,
                order_type='market', source='auto', margin_used=0.0, note='t', sdata={}, cfg={},
                app_id='A', token='T', exec_mode='auto'))
        self.assertEqual(self.db.query(Order).count(), 0)        # no "rejected" row, no daily slot used
        self.assertIsNotNone(self.enter())                       # and the very next attempt is allowed

    def test_broker_average_is_not_trusted_when_the_symbol_was_traded_twice_today(self):
        first = self.open_pos()
        self.fy.fill(self.fy.by_tag(f'rr{first.id}s')[0]['id'], 95.0)       # trade 1 stopped out at 95
        self.sync(); self.sync()
        second = self.open_pos()
        self.fy.ltp[SYM] = 103.0
        for bid in [w['id'] for w in self.fy.working()]:
            self.fy.cancel_order({'id': bid})
        self.fy.place_order({'symbol': SYM, 'qty': 10, 'type': 2, 'side': -1, 'productType': 'INTRADAY'})
        self.fy.fill(str(1000 + self.fy.seq), 102.0)                        # FYERS closes trade 2 at 102
        self.sync(); self.sync()
        r = self.row(second)
        self.assertEqual(r.status, 'closed')
        # The user's own exit fill (audit L-A7, 2026-12-18): exactly the 10 shares, at 102 - neither the day's blended
        # 98.5 average nor the last price (103)
        self.assertEqual(r.exit_price, 102.0)
        self.assertNotIn('approximate', r.note)

    def test_closed_position_keeps_cancelling_a_surviving_stop(self):
        o = self.open_pos()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}t')[0]['id'], 110.0)    # target hits
        self.fy.fail_cancels = 1                                        # ...and cancelling the stop fails
        self.sync()
        self.assertEqual(self.row(o).status, 'closed')
        self.assertEqual(len([w for w in self.fy.working() if w['type'] == 3]), 1)   # the stop is still live
        self.run_tick()                                                 # the sweep picks the closed row up
        self.assertEqual(self.fy.working(), [])                         # nothing left that could sell again
        self.assertEqual(self.fy.net(SYM), 0)

    def test_web_close_and_engine_exit_at_the_same_moment_send_one_order(self):
        o = self.open_pos()
        db2 = sessionmaker(bind=self.engine, autoflush=False, future=True)()
        try:
            row1, row2 = self.db.get(Order, o.id), db2.get(Order, o.id)   # both loaded before either acts
            u2 = db2.get(User, self.user.id)
            oe._exit_live(self.db, self.user, 'A', 'T', row1, 'square_off')
            oe._exit_live(db2, u2, 'A', 'T', row2, 'manual')
        finally:
            db2.close()
        self.assertEqual(len(self.exits(o)), 1)

    def test_row_left_open_from_an_earlier_day_is_closed_without_an_order(self):
        o = self.open_pos()
        self.fy.orders.clear()                           # a new day: the broker's book and positions are empty
        self.assertTrue(self.exit(o))
        self.assertEqual(self.fy.orders, {})             # nothing sold against a flat account
        self.assertEqual(self.row(o).status, 'closed')

    def test_flat_account_closes_a_stale_open_row_on_sync(self):
        o = self.open_pos()
        self.fy.orders.clear()
        self.sync()
        self.assertEqual((self.row(o).status, self.fy.orders), ('closed', {}))

    def test_stop_accepted_but_slow_to_appear_is_not_placed_twice(self):
        o = self.enter()
        self.fy.fill(self.fy.by_tag(f'rr{o.id}')[0]['id'], 100.0)
        self.fy.fail_next = ['reply_lost']               # the stop is accepted, the reply is lost...
        self.fy.hide_new_for_reads = 2                   # ...and it is missing from the next two book reads
        self.sync()
        self.fy.hide_new_for_reads = 0
        self.sync(); self.sync()                         # passes while the book still lags
        self.assertEqual(len(self.fy.by_tag(f'rr{o.id}s')), 1)
        self.sync()
        self.assertEqual(self.row(o).stop_order_id, self.fy.by_tag(f'rr{o.id}s')[0]['id'])

    def test_day_pnl_ignores_simulation_and_the_other_mode(self):
        for mode, sim, pnl in (('paper', 1, -50000), ('paper', 0, -9000), ('live', 0, -700)):
            self.db.add(Order(user_id=self.user.id, symbol='Y', side='LONG', qty=1, entry=100, status='closed',
                              mode=mode, sim=sim, source='auto', pnl=pnl, closed_at=datetime.utcnow()))
        self.db.commit()
        self.assertEqual(oe._day_pnl(self.db, self.user, {}), -700)      # live user: live rows only

    def test_loss_guard_flattens_even_when_no_entry_pass_runs_for_the_user(self):
        o = self.open_pos()
        self.db.add(Order(user_id=self.user.id, symbol='Y', side='LONG', qty=1, entry=100, status='closed',
                          mode='live', sim=0, source='manual', pnl=-999999, closed_at=datetime.utcnow()))
        self.db.commit()
        with patch.object(oe, '_price_map', return_value={}), \
             patch('radar.utils.load_config', return_value={'capital_inr': 196000, 'daily_max_loss_pct': 3}):
            oe._loss_guard(self.db, {'capital_inr': 196000, 'daily_max_loss_pct': 3})
        self.assertEqual(len(self.exits(o)), 1)          # the open live position is being exited

    def test_semi_status_fits_the_database_column(self):
        self.assertLessEqual(len('awaiting'), Order.__table__.c.status.type.length)


if __name__ == '__main__':
    unittest.main()
