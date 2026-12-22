"""P4: the order-engine lease - exactly one engine acts, handover is clean, and a holder that loses the lease
stops acting before anyone else can take it (no split brain)."""
import asyncio
import threading
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server import order_engine as oe
from server.models import Base, EngineLease


class LeaseFixture(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.Session = sessionmaker(bind=eng, autoflush=False, future=True)
        self.db = self.Session()
        self.clock = [datetime(2026, 12, 16, 5, 0, 0)]                 # naive UTC, like the code
        p = patch.object(oe, 'datetime', wraps=datetime)
        m = p.start(); self.addCleanup(p.stop)
        m.utcnow.side_effect = lambda: self.clock[0]
        oe._LEASE_LOST.clear()
        self.addCleanup(oe._LEASE_LOST.clear)

    def tick(self, seconds):
        self.clock[0] += timedelta(seconds=seconds)

    def holder(self):
        self.db.expire_all()
        row = self.db.get(EngineLease, 'order-engine')
        return row.holder if row else None


class HandoverTest(LeaseFixture):
    def test_first_engine_takes_it_second_waits(self):
        self.assertTrue(oe._hold_lease(self.db, 'A'))
        self.assertFalse(oe._hold_lease(self.db, 'B'))
        self.tick(10); self.assertTrue(oe._hold_lease(self.db, 'A'))      # renewals keep it
        self.tick(40); self.assertFalse(oe._hold_lease(self.db, 'B'))     # 40s after the last renewal: still A's
        self.assertEqual(self.holder(), 'A')

    def test_expired_lease_is_taken_only_after_the_skew_grace(self):
        oe._hold_lease(self.db, 'A')
        self.tick(oe._LEASE_TTL_SECONDS + 1)                               # expired by 1s
        self.assertFalse(oe._hold_lease(self.db, 'B'), 'taken inside the clock-skew grace')
        self.tick(oe._LEASE_TAKEOVER_GRACE_SECONDS)
        self.assertTrue(oe._hold_lease(self.db, 'B'))
        self.assertEqual(self.holder(), 'B')
        self.assertFalse(oe._hold_lease(self.db, 'A'))                    # the old holder cannot renew it back

    def test_clean_release_hands_over_at_once(self):
        oe._hold_lease(self.db, 'A')
        with patch('server.db.SessionLocal', self.Session):
            oe._release_lease('B')                                        # not the holder: no effect
            self.assertEqual(self.holder(), 'A')
            oe._release_lease('A')
        self.assertIsNone(self.holder())
        self.assertTrue(oe._hold_lease(self.db, 'B'))

    def test_two_engines_racing_for_a_fresh_row_one_wins(self):
        s2 = self.Session()
        a = oe._hold_lease(self.db, 'A')
        b = oe._hold_lease(s2, 'B')
        self.assertEqual((a, b), (True, False))

    def test_fencing_the_loser_stops_within_one_heartbeat_before_anyone_can_take_over(self):
        # A held it; A's renewals start failing (DB blip on A's side). A finds out at its next heartbeat (<=10s);
        # nobody else can take the lease before TTL + grace (50s) - A has stopped acting long before.
        self.assertGreater(oe._LEASE_TTL_SECONDS + oe._LEASE_TAKEOVER_GRACE_SECONDS, 2 * oe._LEASE_HEARTBEAT_SECONDS)
        self.assertFalse(oe._pass_must_stop())
        oe._LEASE_LOST.set()
        self.assertTrue(oe._pass_must_stop())


class LostLeaseStopsThePassTest(LeaseFixture):
    def test_a_running_pass_stops_at_the_next_user_when_the_lease_is_lost(self):
        from server.models import Household, Order, User
        h = Household(name='h'); self.db.add(h); self.db.flush()
        users = []
        for i in range(3):
            u = User(household_id=h.id, email=f'u{i}@example.test', name=f'U{i}'); self.db.add(u); self.db.flush()
            self.db.add(Order(user_id=u.id, symbol='NSE:BEL-EQ', side='LONG', qty=1, entry=100, stop=99,
                              status='open', source='auto', mode='paper'))
            users.append(u.id)
        self.db.commit()
        seen = []

        def price_map(db, user):
            seen.append(user.id)
            oe._LEASE_LOST.set()                       # lost while handling the first user
            return {}
        squared, entries = [], []
        with patch.object(oe, '_price_map', side_effect=price_map), \
             patch.object(oe, '_auto_trade', side_effect=lambda db: entries.append('orb') or 0), \
             patch.object(oe, '_auto_trade_smc', side_effect=lambda db: entries.append('smc') or 0), \
             patch.object(oe, '_expire_awaiting', return_value=0), patch.object(oe, '_loss_guard', return_value=0), \
             patch.object(oe, '_book_only_passes'), \
             patch.object(oe, '_square_off_paper', side_effect=lambda db: squared.append(1) or 0), \
             patch.object(oe, '_square_off_live', return_value=0), patch.object(oe, '_square_off_sim', return_value=0):
            oe.tick(self.db, False)
            self.assertEqual(len(seen), 1, 'the pass carried on for other users after losing the lease')
            self.assertEqual(squared, [], 'square-off ran after the lease was lost')
            self.assertEqual(entries, ['orb', 'smc'])  # (before the loss)
            seen.clear(); entries.clear()
            oe.tick(self.db, False)                    # a pass that starts without the lease does nothing
            self.assertEqual((seen, entries, squared), ([], [], []))


class ShutdownTest(unittest.TestCase):
    """run_order_engine: on shutdown the lease is released only if the running pass has really finished."""

    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.Session = sessionmaker(bind=eng, autoflush=False, future=True)
        oe._LEASE_LOST.clear()

    def run_engine(self, tick_fn):
        async def main():
            with patch('server.db.SessionLocal', self.Session), \
                 patch('radar.utils.now_ist', return_value=datetime(2026, 12, 16, 10, 0, tzinfo=IST)), \
                 patch('radar.utils.is_market_day', return_value=True), \
                 patch.object(oe, 'tick', side_effect=tick_fn), \
                 patch.object(oe, '_SHUTDOWN_WAIT_SECONDS', 0.3), \
                 patch('server.broker_orders.refresh_tick_sizes', return_value=0), \
                 patch('server.order_ws.sync_order_sockets', return_value=0):
                task = asyncio.ensure_future(oe.run_order_engine())
                for _ in range(100):
                    await asyncio.sleep(0.02)
                    if entered.is_set():
                        break
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        entered = threading.Event()
        self.entered = entered
        asyncio.run(main())
        db = self.Session()
        row = db.get(EngineLease, 'order-engine')
        return row.holder if row else None

    def test_a_pass_still_running_keeps_the_lease(self):
        release = threading.Event()

        def slow(db, force):
            self.entered.set()
            release.wait(5)
        try:
            holder = self.run_engine(slow)
        finally:
            release.set()
        self.assertIsNotNone(holder, 'lease released while the pass thread was still running')

    def test_a_finished_pass_releases_the_lease(self):
        def quick(db, force):
            self.entered.set()
        self.assertIsNone(self.run_engine(quick))


if __name__ == '__main__':
    unittest.main()


# ---- review 2026-12-19: fence every broker-acting step, a lease deadline, socket handling ------------------
class FenceEveryStepTest(LeaseFixture):
    """The broker-acting steps run for real here; only their innermost broker/price leaves are stubbed."""

    def _users(self, n, mode='live'):
        from server.models import Household, Order, User
        h = Household(name='h'); self.db.add(h); self.db.flush()
        ids = []
        for i in range(n):
            u = User(household_id=h.id, email=f'f{i}@example.test', name=f'F{i}', trading_mode=mode)
            self.db.add(u); self.db.flush()
            self.db.add(Order(user_id=u.id, symbol='NSE:BEL-EQ', side='LONG', qty=1, entry=100, stop=99,
                              status='open', source='auto', mode=mode))
            ids.append(u.id)
        self.db.commit()
        return ids

    def _leaves(self, calls, lose_on=None):
        def flatten(db, u, pm, cfg, reason):
            calls.append(('flatten', u.id))
            if lose_on == 'flatten':
                oe._LEASE_LOST.set()
            return 1

        def sync(db, u, rows):
            calls.append(('sync', u.id))
            if lose_on == 'sync':
                oe._LEASE_LOST.set()
            return 0
        return [patch.object(oe, '_flatten_user_auto', side_effect=flatten),
                patch.object(oe, '_sync_live', side_effect=sync),
                patch.object(oe, '_account_gate', return_value=(False, 'daily loss limit', True)),
                patch.object(oe, '_trading_capital', return_value=100000.0),
                patch.object(oe, '_price_map', return_value={}),
                patch.object(oe, '_alert_manual_on_breach'),
                patch.object(oe, '_one_book', return_value=True),
                patch('radar.utils.now_ist', return_value=datetime(2026, 12, 16, 11, 0, tzinfo=IST)),
                patch('radar.utils.is_market_day', return_value=True)]

    def _run(self, fn, *a, lose_on=None):
        calls = []
        ps = self._leaves(calls, lose_on)
        for p in ps:
            p.start()
        try:
            fn(*a)
        finally:
            for p in ps:
                p.stop()
        return calls

    def test_a_pass_that_starts_without_the_lease_touches_nothing(self):
        self._users(2)
        oe._LEASE_LOST.set()
        with patch.object(oe, '_auto_trade') as a, patch.object(oe, '_auto_trade_smc') as b, \
             patch.object(oe, '_expire_awaiting') as ex:
            calls = self._run(oe.tick, self.db, True)
        self.assertEqual(calls, [])
        a.assert_not_called(); b.assert_not_called(); ex.assert_not_called()

    def test_loss_guard_stops_at_the_next_user(self):
        self._users(3)
        calls = self._run(oe._loss_guard, self.db, {}, lose_on='flatten')
        self.assertEqual(len([c for c in calls if c[0] == 'flatten']), 1)

    def test_book_only_pass_stops_at_the_next_user(self):
        self._users(3)
        oe._BOOK_ONLY_AT.clear()
        calls = self._run(oe._book_only_passes, self.db, set(), lose_on='sync')
        self.assertEqual(len([c for c in calls if c[0] == 'sync']), 1)

    def test_lease_lost_during_the_loss_guard_skips_book_sync_and_square_off(self):
        self._users(2)
        with patch.object(oe, '_auto_trade', return_value=0), patch.object(oe, '_auto_trade_smc', return_value=0), \
             patch.object(oe, '_expire_awaiting', return_value=0), \
             patch.object(oe, '_square_off_live', side_effect=AssertionError('square-off after the lease was lost')), \
             patch.object(oe, '_square_off_paper', side_effect=AssertionError('square-off')), \
             patch.object(oe, '_square_off_sim', return_value=0):
            calls = self._run(oe.tick, self.db, True, lose_on='flatten')
        self.assertEqual(calls, [('flatten', calls[0][1])])


class LeaseDeadlineTest(unittest.TestCase):
    def tearDown(self):
        oe._LEASE_RENEWED_AT[0] = None
        oe._LEASE_LOST.clear()

    def test_a_pass_stops_once_the_last_good_renewal_is_too_old(self):
        import time
        oe._LEASE_RENEWED_AT[0] = None
        self.assertFalse(oe._pass_must_stop())                       # no engine loop: no deadline
        oe._LEASE_RENEWED_AT[0] = time.monotonic()
        self.assertFalse(oe._pass_must_stop())
        oe._LEASE_RENEWED_AT[0] = time.monotonic() - (oe._LEASE_TTL_SECONDS - oe._LEASE_SAFETY_SECONDS) - 1
        self.assertTrue(oe._pass_must_stop(), 'a hung heartbeat must not let the pass act until the TTL')
        self.assertLess(oe._LEASE_TTL_SECONDS - oe._LEASE_SAFETY_SECONDS, oe._LEASE_TTL_SECONDS)

    def test_leadership_decisions(self):
        d = oe._lease_decision
        fresh, stale = 0.0, 999.0
        # held: leader; regaining it reopens the sockets at once
        self.assertEqual(d(False, 'held', fresh), (True, False, True))
        self.assertEqual(d(None, 'held', fresh), (True, False, True))
        self.assertEqual(d(True, 'held', fresh), (True, False, False))
        # another engine holds it: stop and close
        self.assertEqual(d(True, 'lost', fresh), (False, True, False))
        self.assertEqual(d(False, 'lost', fresh), (False, False, False))
        # one transient error while our lease is still valid: keep everything
        self.assertEqual(d(True, 'error', fresh), (True, False, False))
        # errors past the deadline: stop and close
        self.assertEqual(d(True, 'error', stale), (False, True, False))
        self.assertEqual(d(None, 'error', fresh), (False, False, False))

    def test_lease_status_tells_lost_from_error(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        S = sessionmaker(bind=eng, autoflush=False, future=True)
        self.assertEqual(oe._lease_status(S(), 'A'), 'held')
        self.assertEqual(oe._lease_status(S(), 'B'), 'lost')
        broken = S()
        with patch.object(broken, 'get_bind', side_effect=RuntimeError('db down')):
            self.assertEqual(oe._lease_status(broken, 'A'), 'error')

    def test_call_timeout_is_applied_to_the_lease_round_trip_and_restored(self):
        class Raw:
            call_timeout = 0
        raw = Raw()
        seen = []

        with oe._call_timeout(raw, 5000):
            seen.append(raw.call_timeout)
        self.assertEqual((seen, raw.call_timeout), ([5000], 0))
        with oe._call_timeout(object(), 5000):                        # SQLite / no driver attribute: no-op
            pass


class SocketCallbackFenceTest(unittest.TestCase):
    def tearDown(self):
        oe._LEASE_LOST.clear()

    def test_an_in_flight_socket_event_does_not_cancel_once_the_lease_is_lost(self):
        from server import order_ws
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        db = sessionmaker(bind=eng, autoflush=False, future=True)()
        from server.models import Household, Order, User
        h = Household(name='h'); db.add(h); db.flush()
        u = User(household_id=h.id, email='s@example.test', name='S'); db.add(u); db.flush()
        db.add(Order(user_id=u.id, symbol='NSE:BEL-EQ', side='LONG', qty=5, entry=100, stop=99, status='open',
                     source='auto', mode='live', stop_order_id='S1', target_order_id='T1')); db.commit()
        oe._LEASE_LOST.set()
        with patch('server.broker_orders.cancel_live_order') as cancel:
            order_ws.apply_order_event(db, u, 'APP', 'tok', {'id': 'S1', 'status': 2, 'qty': 5, 'filledQty': 5})
        cancel.assert_not_called()
        oe._LEASE_LOST.clear()
        with patch('server.broker_orders.cancel_live_order') as cancel:
            order_ws.apply_order_event(db, u, 'APP', 'tok', {'id': 'S1', 'status': 2, 'qty': 5, 'filledQty': 5})
        cancel.assert_called_once()


class OracleTimeoutsTest(unittest.TestCase):
    def test_connect_args_and_per_connection_call_timeout(self):
        from server import db as sdb
        a = sdb.oracle_connect_args('dsn')
        self.assertEqual((a['dsn'], a['tcp_connect_timeout'], a['expire_time']), ('dsn', 10.0, 1))
        conn = type('Raw', (), {'call_timeout': 0})()
        sdb._oracle_on_connect(conn, None)
        self.assertEqual(conn.call_timeout, 120000)
        self.assertLess(oe._LEASE_CALL_TIMEOUT_MS / 1000, oe._LEASE_ATTEMPT_SECONDS)


# ---- review round 2 ---------------------------------------------------------------------------------------
class LeaseConnectionTimeoutTest(unittest.TestCase):
    def test_the_short_lease_limit_never_leaks_to_another_checkout(self):
        import sqlite3
        import tempfile
        from sqlalchemy.pool import QueuePool

        class Conn(sqlite3.Connection):
            call_timeout = 120000
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        path = f'{d.name}/l.db'
        eng = create_engine('sqlite://', creator=lambda: sqlite3.connect(path, factory=Conn, check_same_thread=False),
                            poolclass=QueuePool, pool_size=1, max_overflow=0, future=True)
        Base.metadata.create_all(eng)
        db = sessionmaker(bind=eng, future=True)()
        from sqlalchemy import event
        at_checkin, at_commit = [], []
        event.listen(eng, 'checkin', lambda dbapi_conn, rec: at_checkin.append(dbapi_conn.call_timeout))
        real = Conn.commit

        def spy(conn_self):
            at_commit.append(conn_self.call_timeout)
            return real(conn_self)
        with patch.object(Conn, 'commit', spy):
            self.assertEqual(oe._lease_status(db, 'A'), 'held')
        self.assertTrue(at_commit and all(v == oe._LEASE_CALL_TIMEOUT_MS for v in at_commit), at_commit)  # limit held
        self.assertTrue(at_checkin and all(v == 120000 for v in at_checkin), at_checkin)  # back to the pool restored
        with eng.connect() as c:
            self.assertEqual(c.connection.driver_connection.call_timeout, 120000)            # restored before return
        self.assertEqual(oe._lease_status(db, 'B'), 'lost')

    def test_the_pool_resets_the_limit_on_every_checkout(self):
        from server import db as sdb
        conn = type('Raw', (), {'call_timeout': 5000})()
        sdb._oracle_on_checkout(conn, None, None)
        self.assertEqual(conn.call_timeout, 120000)


class SlowDatabaseBalanceTest(unittest.TestCase):
    def test_a_slow_but_working_database_does_not_fence_the_only_engine(self):
        self.assertEqual(oe._LEASE_TTL_SECONDS, 60)
        self.assertEqual(oe._LEASE_SAFETY_SECONDS, 15)
        self.assertGreaterEqual(oe._LEASE_CALL_TIMEOUT_MS, 15000)
        self.assertGreaterEqual(oe._LEASE_ATTEMPT_SECONDS, 20)
        # one slow attempt (at its cap) plus a heartbeat interval still fits inside the deadline
        self.assertLess(oe._LEASE_ATTEMPT_SECONDS + oe._LEASE_HEARTBEAT_SECONDS,
                        oe._LEASE_TTL_SECONDS - oe._LEASE_SAFETY_SECONDS)
        # and the deadline still trips well before anyone else may take the lease
        self.assertLess(oe._LEASE_TTL_SECONDS - oe._LEASE_SAFETY_SECONDS,
                        oe._LEASE_TTL_SECONDS + oe._LEASE_TAKEOVER_GRACE_SECONDS)


class StandbyAlertTest(unittest.TestCase):
    def setUp(self):
        oe._STANDBY_ALERT_AT[0] = None

    def test_one_loud_alert_when_the_active_engine_stops_acting(self):
        sent = []
        with patch.object(oe, '_send_owner_alert', side_effect=lambda text: sent.append(text)):
            oe._alert_standby('lease lost', now_mono=1000.0)
            oe._alert_standby('deadline passed', now_mono=1100.0)      # same incident: not again
            self.assertEqual(len(sent), 1)
            self.assertIn('order engine', sent[0].lower())
            oe._alert_standby('again later', now_mono=1000.0 + oe._STANDBY_ALERT_EVERY_SECONDS + 1)
            self.assertEqual(len(sent), 2)

    def test_the_alert_never_raises(self):
        with patch.object(oe, '_send_owner_alert', side_effect=RuntimeError('telegram down')):
            oe._alert_standby('x', now_mono=5.0)


class LeaseOnAFreshConnectionTest(unittest.TestCase):
    """2026-12-22: the lease was lost four times when a pooled Oracle connection had died silently; a fresh one took 0.1 s."""
    def test_oracle_gets_its_own_engine_without_a_pool_and_sqlite_keeps_its_bind(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from sqlalchemy.pool import NullPool
        from server import order_engine as oe
        lite = SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))
        self.assertIs(oe._lease_bind(lite), lite)
        oe._LEASE_ENGINE.clear()
        made = []
        with patch('sqlalchemy.create_engine', side_effect=lambda url, **k: made.append((url, k)) or SimpleNamespace(k=k)), \
                patch.dict('os.environ', {'DB_DSN': '(description=(address=(host=x)))'}):
            ora = SimpleNamespace(dialect=SimpleNamespace(name='oracle'), url='oracle+oracledb://u:p@')
            a, b = oe._lease_bind(ora), oe._lease_bind(ora)
        self.assertIs(a, b)
        self.assertEqual(len(made), 1)
        self.assertIs(made[0][1]['poolclass'], NullPool)
        self.assertEqual(made[0][1]['connect_args']['dsn'], '(description=(address=(host=x)))')

    def test_a_failure_says_why(self):
        from unittest.mock import MagicMock
        from server import order_engine as oe
        db = MagicMock(); db.get_bind.return_value.dialect.name = 'sqlite'; db.get_bind.return_value.connect.side_effect = OSError('Broken pipe')
        self.assertEqual(oe._lease_status(db, 'h'), 'error')
        self.assertIn('OSError: Broken pipe', oe._LEASE_LAST_ERROR[0])

