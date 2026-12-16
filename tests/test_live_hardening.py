"""Live-path hardening: per-symbol tick sizes, margin cache, the single-engine lease, and a semi-mode
confirm that can only fire once."""
import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server import broker_orders as bo
from server import order_engine as oe
from server.models import Base, EngineLease, Order, User
from server.routers import trading
from tests.fake_fyers import FakeFyers
from tests.tick_fixture import clear_tick_map, install_tick_map

MASTER = '''1,RELIANCE INDUSTRIES,0,1,0.1,INE1,0915-1530,2026-11-06,,NSE:RELIANCE-EQ,10,10,2885,RELIANCE
2,VODAFONE IDEA,0,1,0.01,INE2,0915-1530,2026-11-06,,NSE:IDEA-EQ,10,10,14366,IDEA
3,MRF LTD,0,1,5.0,INE3,0915-1530,2026-11-06,,NSE:MRF-EQ,10,10,2277,MRF
4,STATE BANK,0,1,0.05,INE4,0915-1530,2026-11-06,,NSE:SBIN-EQ,10,10,3045,SBIN
'''


class TickSizeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()) / 'nse_symbols.csv'
        self.tmp.write_text(MASTER)
        self.p = patch.object(bo, '_tick_master_path', return_value=self.tmp); self.p.start()
        bo._TICK_MAP.clear(); bo._TICK_MTIME = None

    def tearDown(self):
        self.p.stop(); bo._TICK_MAP.clear(); bo._TICK_MTIME = None

    def test_prices_round_to_each_symbols_own_tick(self):
        self.assertEqual(bo._tick(1234.55, 'NSE:RELIANCE-EQ'), 1234.6)    # 0.10 tick: 1234.55 is NOT valid
        self.assertEqual(bo._tick(7.384, 'NSE:IDEA-EQ'), 7.38)            # 0.01 tick: keep the precision
        self.assertEqual(bo._tick(131202.0, 'NSE:MRF-EQ'), 131200.0)      # 5.00 tick
        self.assertEqual(bo._tick(812.13, 'NSE:SBIN-EQ'), 812.15)
        self.assertEqual(bo._tick(310.13, 'NSE:UNKNOWN-EQ'), 310.15)      # unknown -> 0.05

    def test_stop_leg_uses_the_symbol_tick(self):
        fy = Mock(); fy.place_order.return_value = {'s': 'ok', 'id': 'L1'}
        with patch.object(bo, '_model', return_value=fy), patch.object(bo, '_valkey_client', return_value=None):
            bo.place_exit_leg('A', 'T', symbol='NSE:RELIANCE-EQ', pos_side='LONG', qty=1, kind='stop', price=1234.55)
        self.assertEqual(fy.place_order.call_args[0][0]['stopPrice'], 1234.6)


class TickSizeReadOnlyDiskTest(unittest.TestCase):
    def test_tick_sizes_load_even_when_the_data_directory_cannot_be_written(self):
        # The web pod's /app/data is read-only: the download must still be USED, and cached somewhere writable.
        tmp = Path(tempfile.mkdtemp())
        readonly, writable = tmp / 'no_such_dir_ro' / 'nse_symbols.csv', tmp / 'cache' / 'nse_symbols.csv'
        resp = Mock(); resp.read.return_value = MASTER.encode(); resp.__enter__ = lambda s: s; resp.__exit__ = lambda *a: False
        real_mkdir = Path.mkdir

        def mkdir(self, *a, **k):
            if 'no_such_dir_ro' in str(self):
                raise PermissionError(13, 'Permission denied')
            return real_mkdir(self, *a, **k)

        bo._TICK_MAP.clear(); bo._TICK_MTIME = None
        try:
            with patch.object(bo, '_tick_master_paths', return_value=[readonly, writable]), \
                 patch('urllib.request.urlopen', return_value=resp), patch.object(Path, 'mkdir', mkdir):
                self.assertEqual(bo.refresh_tick_sizes(), 4)
                self.assertEqual(bo.tick_size('NSE:RELIANCE-EQ'), 0.1)
                self.assertTrue(writable.exists())               # cached in the fallback location
                bo._TICK_MAP.clear(); bo._TICK_MTIME = None
                self.assertEqual(bo.refresh_tick_sizes(), 4)     # second call: served from today's cache
        finally:
            bo._TICK_MAP.clear(); bo._TICK_MTIME = None


class MarginCacheTest(unittest.TestCase):
    def test_same_ticket_is_looked_up_once_and_cleared_on_a_fill(self):
        bo._MARGIN_CACHE.clear()
        with patch.object(bo, '_fetch_order_margin', return_value={'margin_total': 1.0, 'margin_avail': 2.0}) as f, \
             patch.object(bo, '_valkey_client', return_value=None):
            for _ in range(5):
                bo.fetch_order_margin('A', 'T', symbol='NSE:X-EQ', qty=10, side='LONG')
            self.assertEqual(f.call_count, 1)
            bo.fetch_order_margin('A', 'T', symbol='NSE:X-EQ', qty=11, side='LONG')
            self.assertEqual(f.call_count, 2)
            bo.invalidate_funds('A')
            bo.fetch_order_margin('A', 'T', symbol='NSE:X-EQ', qty=10, side='LONG')
            self.assertEqual(f.call_count, 3)


class _Db(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False},
                                    poolclass=StaticPool, future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, future=True)
        self.db = self.Session()

    def tearDown(self):
        self.db.close(); self.engine.dispose()


class EngineLeaseTest(_Db):
    def test_only_one_engine_holds_the_lease_until_it_stops_renewing(self):
        self.assertTrue(oe._hold_lease(self.db, 'scanner-pod'))
        self.assertFalse(oe._hold_lease(self.db, 'order-engine-pod'))     # second engine idles
        self.assertTrue(oe._hold_lease(self.db, 'scanner-pod'))           # holder renews
        row = self.db.query(EngineLease).one()
        row.expires_at = datetime.utcnow() - timedelta(seconds=1); self.db.commit()   # holder died
        self.assertTrue(oe._hold_lease(self.db, 'order-engine-pod'))      # takeover
        self.assertFalse(oe._hold_lease(self.db, 'scanner-pod'))


class LeaseHeartbeatTest(_Db):
    def test_crashed_engine_is_replaced_within_the_ttl_and_a_released_one_at_once(self):
        self.assertLessEqual(oe._LEASE_TTL_SECONDS, 60)
        self.assertLess(oe._LEASE_HEARTBEAT_SECONDS * 3, oe._LEASE_TTL_SECONDS)   # survives two missed beats
        self.assertTrue(oe._hold_lease(self.db, 'pod-a'))
        with patch('server.db.SessionLocal', self.Session):
            oe._release_lease('pod-b')                                   # a standby can't release it
            self.assertFalse(oe._hold_lease(self.db, 'pod-b'))
            oe._release_lease('pod-a')                                   # clean shutdown
        self.assertTrue(oe._hold_lease(self.db, 'pod-b'))


class ShutdownTest(_Db):
    def test_lease_is_released_only_after_the_running_pass_finishes_even_with_two_cancels(self):
        import time
        events = []

        def slow_pass(db, live_sync=True):
            time.sleep(1.0); events.append(('pass_done', time.monotonic())); return 0

        async def scenario():
            task = asyncio.create_task(oe.run_order_engine())
            await asyncio.sleep(0.3)            # a pass is now running in its worker thread
            task.cancel()                       # the app's shutdown cancels the task...
            await asyncio.sleep(0.2)
            task.cancel()                       # ...and the event loop cancels it again moments later
            await asyncio.gather(task, return_exceptions=True)

        with patch.object(oe, 'tick', slow_pass), patch.object(oe.scanners, 'any_sim_active', return_value=True), \
             patch('server.db.SessionLocal', self.Session), patch.object(oe, '_hold_lease', return_value=True), \
             patch.object(oe, '_release_lease', side_effect=lambda h: events.append(('released', time.monotonic()))), \
             patch('server.broker_orders.refresh_tick_sizes', return_value=1), \
             patch('server.order_ws.sync_order_sockets', return_value=None):
            asyncio.run(scenario())
        self.assertEqual([e[0] for e in events], ['pass_done', 'released'])


class SemiConfirmOnceTest(_Db):
    def setUp(self):
        super().setUp()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()
        self.o = Order(user_id=self.user.id, symbol='X', side='LONG', qty=10, entry=100, stop=95, target=110,
                       status='awaiting', mode='live', source='auto', order_type='market')
        self.db.add(self.o); self.db.commit()
        self.fy = FakeFyers(); self.fy.auto_fill_market = False
        bo._GOVS.clear(); bo._BREAKERS.clear()
        self.ps = [patch.object(bo, '_model', return_value=self.fy), patch.object(bo, '_valkey_client', return_value=None),
                   patch.object(oe, '_live_creds', return_value=('A', 'T')),
                   patch.object(trading, '_revalidate_live_confirm', return_value=None)]
        for p in self.ps:
            p.start()

    def tearDown(self):
        for p in self.ps:
            p.stop()
        super().tearDown()

    def confirm(self):
        return asyncio.run(trading.confirm_order(self.o.id, self.user, self.db))

    def test_second_confirm_places_nothing(self):
        self.assertEqual(self.confirm()['status'], 'pending')
        self.assertEqual(self.confirm().status_code, 400)       # no longer awaiting
        self.assertEqual(len(self.fy.orders), 1)

    def test_confirm_that_loses_the_race_places_nothing(self):
        def other_device_wins(*a, **k):          # another request claims the ticket while this one validates
            s2 = self.Session(); s2.query(Order).filter_by(id=self.o.id).update({'status': 'pending'}); s2.commit(); s2.close()
        with patch.object(trading, '_revalidate_live_confirm', side_effect=other_device_wins):
            self.assertEqual(self.confirm().status_code, 409)
        self.assertEqual(self.fy.orders, {})

    def test_broker_rejection_hands_the_ticket_back(self):
        self.fy.fail_next = ['reject']
        self.assertEqual(self.confirm().status_code, 400)
        self.db.expire_all()
        self.assertEqual(self.db.get(Order, self.o.id).status, 'awaiting')

    def test_old_ticket_confirmed_with_a_lost_reply_is_not_released_early(self):
        # The grace clock starts when the order is SENT, not when the ticket was prepared.
        self.o.created_at = datetime.utcnow() - timedelta(minutes=10); self.db.commit()
        self.fy.fail_next = ['reply_lost']
        with patch.object(oe.scanners, '_own_broker', return_value=Mock(app_id='A', token_enc=b'x')), \
             patch.object(oe.scanners, '_token_is_fresh_today', return_value=True), \
             patch('server.crypto.decrypt', return_value='T'):
            self.assertEqual(self.confirm()['status'], 'pending')
            self.fy._hidden[next(iter(self.fy.orders))] = 1          # not in the book on the first read
            row = self.db.get(Order, self.o.id)
            oe._sync_live(self.db, self.user, [row]); self.db.commit()
            self.assertEqual(row.status, 'pending')                   # NOT "not found at broker"
            oe._sync_live(self.db, self.user, [row]); self.db.commit()
        self.assertEqual(row.broker_order_id, self.fy.by_tag(f'rr{self.o.id}')[0]['id'])

    def test_confirm_is_refused_after_trading_is_stopped(self):
        from server.models import Settings
        self.db.add(Settings(user_id=self.user.id, data={'trading_halted': True})); self.db.commit()
        self.db.refresh(self.user)
        self.assertEqual(self.confirm().status_code, 409)
        self.assertEqual(self.fy.orders, {})

    def test_lost_reply_stays_pending_for_the_engine_to_match(self):
        self.fy.fail_next = ['reply_lost']
        self.assertEqual(self.confirm()['status'], 'pending')
        self.assertEqual(len(self.fy.by_tag(f'rr{self.o.id}')), 1)
        self.assertEqual(self.confirm().status_code, 400)       # no longer awaiting
        self.assertEqual(len(self.fy.orders), 1)


if __name__ == '__main__':
    unittest.main()


class TokenExpiryTest(unittest.TestCase):
    """FYERS tokens die at ~06:00 IST the morning after they are minted."""
    def fresh(self, minted, now):
        from radar.utils import IST
        from server import scanners
        conn = Mock(token_refreshed_at=datetime(*minted, tzinfo=IST))
        with patch.object(scanners, 'now_ist', return_value=datetime(*now, tzinfo=IST)):
            return scanners._token_is_fresh_today(conn)

    def test_morning_login_is_good_all_session(self):
        self.assertTrue(self.fresh((2026, 12, 9, 9, 21), (2026, 12, 9, 15, 20)))

    def test_login_after_midnight_is_dead_by_six(self):
        self.assertTrue(self.fresh((2026, 12, 9, 0, 30), (2026, 12, 9, 5, 59)))
        self.assertFalse(self.fresh((2026, 12, 9, 0, 30), (2026, 12, 9, 9, 15)))   # the overnight-login trap

    def test_yesterdays_login_is_not_good_today(self):
        self.assertFalse(self.fresh((2026, 12, 8, 21, 0), (2026, 12, 9, 9, 15)))


class KillSwitchOrderTest(unittest.TestCase):
    def test_manual_stop_does_not_disable_the_loss_limit_flatten(self):
        block, reason, flatten = oe._account_decision(
            halted=True, day_pnl=-7000, capital=196000, loss_pct=3, open_count=2, max_concurrent=12,
            opened_today=5, max_trades=30, recent_pnls=[], pause_after=3)
        self.assertTrue(block and flatten)
        self.assertIn('daily loss', reason)


class FlatPriceSymbolTest(_Db):
    def test_auto_and_by_hand_rows_in_the_same_stock_are_recognised_as_the_same_symbol(self):
        now = datetime.utcnow()
        a = Order(user_id=1, symbol='SBIN', side='LONG', qty=1, entry=100, fill_price=100, status='open',
                  mode='live', source='auto', broker_order_id='1', created_at=now)
        b = Order(user_id=1, symbol='NSE:SBIN-EQ', side='LONG', qty=1, entry=100, fill_price=100, status='closed',
                  mode='live', source='manual', broker_order_id='2', created_at=now)
        self.db.add_all([a, b]); self.db.commit()
        net = {'sell_avg': 98.5, 'last_price': 103.0}
        self.assertEqual(oe._flat_exit_price(self.db, a, net), (103.0, 'approx'))      # two trades: average is a blend
        self.db.delete(b); self.db.commit()
        self.assertEqual(oe._flat_exit_price(self.db, a, net), (98.5, 'exact'))        # only trade: average is exact


class AutoUniverseTest(unittest.TestCase):
    def test_only_the_most_traded_names_are_auto_traded(self):
        rows = [{'symbol': f'NSE:S{i}-EQ', 'turnover_cr': 1000 - i} for i in range(100)]
        top = oe._auto_universe(rows, {'orb_auto_top_n': 25})
        self.assertEqual(len(top), 25)
        self.assertIn('S0', top); self.assertIn('S24', top); self.assertNotIn('S25', top)

    def test_a_stock_the_user_pinned_stays_auto_tradable(self):
        rows = [{'symbol': f'NSE:S{i}-EQ', 'turnover_cr': 1000 - i} for i in range(100)]
        rows[80]['source'] = 'MORNING'
        top = oe._auto_universe(rows, {'orb_auto_top_n': 25})
        self.assertIn('S80', top); self.assertNotIn('S81', top)

    def test_limit_off_or_no_turnover_data_means_no_restriction(self):
        rows = [{'symbol': 'NSE:A-EQ', 'turnover_cr': 5}]
        self.assertIsNone(oe._auto_universe(rows, {'orb_auto_top_n': 0}))
        self.assertIsNone(oe._auto_universe([{'symbol': 'NSE:A-EQ'}], {'orb_auto_top_n': 25}))
        self.assertEqual(__import__('json').load(open('config.json'))['orb_auto_top_n'], 100)   # owner's choice 2026-12-14: trade the whole scan list


class StopTargetEditTest(_Db):
    """A stop/target edit is checked against the CURRENT price for an open position."""
    def setUp(self):
        super().setUp()
        self.user = User(email='u@x', name='U', trading_mode='paper', household_id=1)
        self.db.add(self.user); self.db.commit()
        self.o = Order(user_id=self.user.id, symbol='TITAN', side='LONG', qty=39, entry=4838, fill_price=4838,
                       stop=4764, status='open', mode='paper', source='auto')
        self.db.add(self.o); self.db.commit()

    def edit(self, kind, value, price):
        req = Mock(); req.json = Mock(side_effect=lambda: asyncio.sleep(0, result={kind: value}))
        fn = trading.update_stop if kind == 'stop' else trading.update_target
        with patch.object(oe, '_price_map', return_value={'TITAN': price} if price else {}):
            return asyncio.run(fn(self.o.id, req, self.user, self.db))

    def test_stop_already_through_the_market_is_refused(self):
        r = self.edit('stop', 4830, 4812)                 # the real case: long, price 4812, stop moved to 4830
        self.assertEqual(r.status_code, 400)
        self.assertIn('use Close', r.body.decode())
        self.db.refresh(self.o); self.assertEqual(self.o.stop, 4764)       # unchanged, position still open

    def test_stop_can_be_moved_past_entry_to_lock_in_profit(self):
        r = self.edit('stop', 4850, 4900)                 # in profit: stop above entry but below the market
        self.assertEqual(r['stop'], 4850)

    def test_ordinary_stop_below_the_market_is_accepted(self):
        self.assertEqual(self.edit('stop', 4800, 4812)['stop'], 4800)

    def test_target_already_passed_is_refused_and_a_real_one_accepted(self):
        self.assertEqual(self.edit('target', 4850, 4900).status_code, 400)
        self.assertEqual(self.edit('target', 4950, 4900)['target'], 4950)

    def test_open_paper_position_without_a_live_price_cannot_be_edited(self):
        # During a feed gap we cannot tell whether the level was already passed; paper would book the exit
        # AT that level, so the edit is refused until a price is available.
        r = self.edit('stop', 4830, None)
        self.assertEqual(r.status_code, 409)
        self.db.refresh(self.o); self.assertEqual(self.o.stop, 4764)

    def test_working_order_uses_its_entry_as_the_reference(self):
        self.o.status = 'pending'; self.o.fill_price = None; self.db.commit()
        self.assertEqual(self.edit('stop', 4850, None).status_code, 400)       # above a long's entry
        self.assertEqual(self.edit('stop', 4800, None)['stop'], 4800)


class LiveTickSizeGuardRegressionTest(_Db):
    """Regression for the CI ``'NoneType' object has no attribute ...`` failures (46 tests, 2026-12-16).

    Root cause: ``_place_auto_order`` guards the LIVE branch with ``broker_orders.tick_sizes_loaded()``.
    Under pytest ``_ensure_tick_sizes`` never downloads, so unless a test LOADS a symbol master the guard
    returns False and the engine pauses the entry — returning None instead of an Order. The shared
    ``install_tick_map()`` helper used to only patch the master PATH, leaving ``_TICK_MAP`` empty; it now
    loads the master too. This test pins that behaviour on the real live entry path."""
    def setUp(self):
        super().setUp()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()
        self.fy = FakeFyers(); self.fy.auto_fill_market = False
        bo._GOVS.clear(); bo._BREAKERS.clear()
        self.patches = [patch.object(bo, '_model', return_value=self.fy),
                        patch.object(bo, '_valkey_client', return_value=None)]
        for p in self.patches:
            p.start()
        clear_tick_map()          # isolate: no symbol master loaded (the original CI state)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        clear_tick_map()
        super().tearDown()

    def _place(self):
        return oe._place_auto_order(self.db, self.user, symbol='X', side='LONG', qty=10, entry=100.0,
                                    stop=95.0, target=110.0, order_type='market', source='auto',
                                    margin_used=0.0, note='t', sdata={}, cfg={}, app_id='A', token='T',
                                    exec_mode='auto')

    def test_live_entry_is_none_without_the_symbol_master_and_places_with_it(self):
        # Without the master the engine pauses the entry and returns None — the very None that crashed the
        # live E2E / auto-order tests with 'NoneType' object has no attribute 'id'/'mode'.
        self.assertIsNone(self._place())
        self.assertEqual(self.db.query(Order).count(), 0)     # no rejected/leftover row from the pause
        patcher = install_tick_map()
        try:
            self.assertTrue(bo.tick_sizes_loaded())
            o = self._place()
            self.assertIsNotNone(o)
            self.assertEqual((o.mode, o.broker_order_id), ('live', self.fy.by_tag(f'rr{o.id}')[0]['id']))
        finally:
            patcher.stop()
            clear_tick_map()
