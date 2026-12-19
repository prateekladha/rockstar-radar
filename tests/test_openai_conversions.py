"""OpenAI Ads Conversions API forwarding (server/openai_conversions.py), against a local fake HTTP server.

Covers: OFF when unconfigured, the request shape (endpoint/pid/Bearer/validate_only), hashing per the docs, the privacy
allow-list, retries with backoff (5xx, 429 + Retry-After), a rejected batch split event by event, dedup, the bounded
queue, never blocking/raising, the first-paper/first-live trade hook, the sign-up and broker-login hooks, the `check`
command, and the site-verification meta tags.
"""
import hashlib
import json
import os
import queue
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server import openai_conversions as oc
from server.models import Base, Order, User


class FakeOpenAI:
    """Records every request. `script` is a list of (status, headers) answered in order, then 200s."""

    def __init__(self):
        self.requests = []
        self.script = []
        self.reject_ids = set()        # a request containing one of these event ids gets a 400
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
                q = parse_qs(urlsplit(self.path).query)
                outer.requests.append({'path': urlsplit(self.path).path, 'query': q, 'body': body,
                                       'auth': self.headers.get('Authorization')})
                status, headers = (outer.script.pop(0) if outer.script else (200, {}))
                if any(e.get('id') in outer.reject_ids for e in body.get('events', [])):
                    status, headers = 400, {}
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{}' if status < 300 else b'{"error":"invalid event"}')

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}/v1/events'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def events(self):
        return [e for r in self.requests for e in r['body'].get('events', [])]


ENV_OFF = {'OPENAI_CONVERSIONS_API_KEY': '', 'OPENAI_PIXEL_ID': ''}


class ConversionsTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOpenAI()
        self.env = patch.dict(os.environ, {
            'OPENAI_CONVERSIONS_API_KEY': 'test-key-not-real', 'OPENAI_PIXEL_ID': 'pix_test',
            'OPENAI_CONVERSIONS_ENDPOINT': self.fake.url, 'OPENAI_CONVERSIONS_VALIDATE_ONLY': '',
            'PUBLIC_BASE_URL': 'https://intraday.live', 'RADAR_DEMO': '', 'SESSION_SECRET': 'test-secret'})
        self.env.start()
        self.fast = [patch.object(oc, 'BACKOFF_BASE', 0.01), patch.object(oc, 'TIMEOUT', 2.0)]
        for p in self.fast:
            p.start()
        oc.flush(5)
        oc._reset_for_tests()

    def tearDown(self):
        oc.flush(5)
        for p in self.fast:
            p.stop()
        self.env.stop()
        self.fake.close()
        oc._reset_for_tests()

    # ---- configuration ----------------------------------------------------------------------------------
    def test_no_session_secret_sends_nothing_and_never_an_unkeyed_id(self):
        # final review C (2026-12-19): without SESSION_SECRET the id fell back to sha256('rr|<uid>') - reversible by
        # hashing small integers. Now no event is sent at all, and the reason is logged once.
        with patch.dict(os.environ, {'SESSION_SECRET': ''}), self.assertLogs(oc.log, 'WARNING') as logs:
            self.assertFalse(oc.track('signup', 7, 'a@b.com'))
            self.assertFalse(oc.track('signup', 8, 'c@d.com'))
            with self.assertRaises(ValueError):
                oc.event_id('signup', 7)
        oc.flush(2)
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(sum('SESSION_SECRET' in m for m in logs.output), 1)

    def test_off_without_key_or_pixel(self):
        for missing in ('OPENAI_CONVERSIONS_API_KEY', 'OPENAI_PIXEL_ID'):
            with patch.dict(os.environ, {missing: ''}):
                self.assertFalse(oc.enabled())
                self.assertFalse(oc.track('signup', 1, 'a@b.com'))
        oc.flush(2)
        self.assertEqual(self.fake.requests, [])

    def test_endpoint_override_only_https_or_localhost(self):
        with patch.dict(os.environ, {'OPENAI_CONVERSIONS_ENDPOINT': 'http://evil.example.com/x'}):
            self.assertEqual(oc._endpoint(), oc.DEFAULT_ENDPOINT)
        with patch.dict(os.environ, {'OPENAI_CONVERSIONS_ENDPOINT': ''}):
            self.assertEqual(oc._endpoint(), 'https://bzr.openai.com/v1/events')

    # ---- event shape + privacy --------------------------------------------------------------------------
    def test_hashing_follows_the_docs(self):
        self.assertEqual(oc.hash_email('  Foo.Bar@Example.COM '), hashlib.sha256(b'foo.bar@example.com').hexdigest())
        self.assertIsNone(oc.hash_email(''))
        self.assertRegex(oc.hash_email('a@b.co'), r'^[0-9a-f]{64}$')

    def test_event_shape_and_allow_list(self):
        ev = oc.build_event('signup', 7, 'X@Y.com', ts_ms=1_000)
        self.assertEqual(ev['id'], oc.event_id('signup', 7))
        self.assertNotIn('-7', ev['id'])
        self.assertEqual(ev['type'], 'registration_completed')
        self.assertEqual(ev['data'], {'type': 'customer_action'})
        self.assertEqual(ev['action_source'], 'web')
        self.assertEqual(ev['source_url'], 'https://intraday.live/')
        self.assertNotIn('custom_event_name', ev)
        self.assertEqual(set(ev), {'id', 'type', 'timestamp_ms', 'action_source', 'source_url', 'data', 'user'})
        self.assertEqual(set(ev['user']), {'emails_sha256', 'external_ids_sha256'})
        self.assertNotIn('x@y.com', json.dumps(ev).lower())
        for kind in ('broker_connected', 'broker_daily_login', 'first_paper_trade', 'first_live_trade'):
            e = oc.build_event(kind, 7, 'x@y.com', dedup_key='20261219')
            self.assertEqual(e['type'], 'custom')
            self.assertEqual(e['custom_event_name'], kind)
            self.assertRegex(e['custom_event_name'], r'^[a-z0-9][a-z0-9_-]{0,62}[a-z0-9]$')
            self.assertEqual(e['data'], {'type': 'custom'})
            self.assertTrue(e['id'].endswith('-20261219'))

    # ---- delivery -----------------------------------------------------------------------------------------
    def test_delivers_with_pid_bearer_and_validate_flag(self):
        self.assertTrue(oc.track('signup', 5, 'u@example.com'))
        self.assertTrue(oc.flush(5))
        self.assertEqual(len(self.fake.requests), 1)
        r = self.fake.requests[0]
        self.assertEqual(r['path'], '/v1/events')
        self.assertEqual(r['query'], {'pid': ['pix_test']})
        self.assertEqual(r['auth'], 'Bearer test-key-not-real')
        self.assertIs(r['body']['validate_only'], False)
        self.assertEqual([e['id'] for e in r['body']['events']], [oc.event_id('signup', 5)])
        self.assertEqual(oc.stats['sent'], 1)

    def test_validate_only_mode(self):
        with patch.dict(os.environ, {'OPENAI_CONVERSIONS_VALIDATE_ONLY': '1'}):
            oc.track('signup', 6, 'u@example.com')
            oc.flush(5)
        self.assertIs(self.fake.requests[0]['body']['validate_only'], True)

    def test_retries_5xx_and_429_with_the_same_event_id(self):
        self.fake.script = [(503, {}), (429, {'Retry-After': '0'}), (200, {})]
        oc.track('first_live_trade', 9, 'u@example.com')
        self.assertTrue(oc.flush(10))
        self.assertEqual(len(self.fake.requests), 3)
        self.assertEqual({e['id'] for e in self.fake.events()}, {oc.event_id('first_live_trade', 9)})
        self.assertEqual(oc.stats['sent'], 1)

    def test_rejected_batch_is_split_so_good_events_still_land(self):
        good = oc.build_event('signup', 1, 'a@example.com')
        bad = oc.build_event('signup', 2, 'b@example.com')
        self.fake.reject_ids = {bad['id']}
        oc._deliver([good, bad])
        sent_ok = [r for r in self.fake.requests if len(r['body']['events']) == 1
                   and r['body']['events'][0]['id'] == good['id']]
        self.assertEqual(len(sent_ok), 1)
        self.assertEqual(oc.stats['sent'], 1)
        self.assertEqual(oc.stats['dropped_rejected'], 1)

    def test_other_4xx_is_not_retried(self):
        self.fake.script = [(422, {})]
        oc.track('signup', 3, 'u@example.com')
        oc.flush(5)
        self.assertEqual(len(self.fake.requests), 1)
        self.assertEqual(oc.stats['dropped_rejected'], 1)

    def test_stale_events_are_not_sent(self):
        old = oc.build_event('signup', 4, 'u@example.com', ts_ms=int(time.time() * 1000) - 8 * 86400 * 1000)
        oc._deliver([old])
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(oc.stats['dropped_stale'], 1)

    def test_dedup_same_milestone_once(self):
        self.assertTrue(oc.track('broker_daily_login', 8, 'u@example.com', dedup_key='20261219'))
        self.assertFalse(oc.track('broker_daily_login', 8, 'u@example.com', dedup_key='20261219'))
        self.assertTrue(oc.track('broker_daily_login', 8, 'u@example.com', dedup_key='20261220'))
        oc.flush(5)
        self.assertEqual(sorted(e['id'] for e in self.fake.events()),
                         sorted(oc.event_id('broker_daily_login', 8, d) for d in ('20261219', '20261220')))
        self.assertEqual(oc.stats['duplicates'], 1)

    def test_dev_user_and_unknown_kind_are_ignored(self):
        self.assertFalse(oc.track('signup', 1, 'dev@local.test'))
        self.assertFalse(oc.track('purchase', 1, 'u@example.com'))

    def test_bounded_queue_drops_instead_of_blocking(self):
        small = queue.Queue(maxsize=1)
        with patch.object(oc, '_q', small), patch.object(oc, '_ensure_worker', lambda: None):
            self.assertTrue(oc.track('signup', 100, 'a@example.com'))
            t0 = time.time()
            self.assertFalse(oc.track('signup', 101, 'b@example.com'))
            self.assertLess(time.time() - t0, 0.2)
        self.assertEqual(oc.stats['dropped_full'], 1)

    def test_unreachable_endpoint_never_blocks_or_raises(self):
        with patch.dict(os.environ, {'OPENAI_CONVERSIONS_ENDPOINT': 'http://127.0.0.1:9/v1/events'}), \
                patch.object(oc, 'MAX_ATTEMPTS', 2):
            t0 = time.time()
            self.assertTrue(oc.track('signup', 11, 'u@example.com'))
            self.assertLess(time.time() - t0, 0.2)
            self.assertTrue(oc.flush(10))
        self.assertEqual(oc.stats['dropped_retries'], 1)
        self.assertNotIn(oc.event_id('signup', 11), oc._seen)          # a later occurrence may try again

    def test_bad_key_pauses_sending_without_splitting_the_batch(self):
        self.fake.script = [(401, {})]
        evs = [oc.build_event('signup', i, f'u{i}@example.com') for i in range(5)]
        oc._deliver(evs)
        self.assertEqual(len(self.fake.requests), 1)               # one request, not one per event
        self.assertEqual(oc.health()['state'], 'auth_failed')
        oc._deliver([oc.build_event('signup', 99, 'z@example.com')])
        self.assertEqual(len(self.fake.requests), 1)               # paused: nothing more is sent
        self.assertEqual(oc.stats['dropped_auth'], 6)

    def test_health(self):
        h = oc.health()
        self.assertEqual(h['state'], 'ok')
        self.assertTrue(h['enabled'])
        with patch.dict(os.environ, ENV_OFF):
            self.assertEqual(oc.health()['state'], 'off')
        self.assertNotIn('test-key-not-real', json.dumps(oc.health()))

    def test_external_id_is_a_keyed_pseudonym(self):
        with patch.dict(os.environ, {'SESSION_SECRET': 'secret-a'}):
            a = oc.hash_external_id(42)
            self.assertEqual(a, oc.hash_external_id(42))           # stable per deployment
        with patch.dict(os.environ, {'SESSION_SECRET': 'secret-b'}):
            b = oc.hash_external_id(42)
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, hashlib.sha256(b'42').hexdigest())  # not a plain hash of a small integer
        self.assertRegex(a, r'^[0-9a-f]{64}$')
        with patch.dict(os.environ, {'SESSION_SECRET': ''}):
            self.assertIsNone(oc.hash_external_id(42))             # no secret -> no external id at all

    def test_shutdown_flush_is_bounded(self):
        with patch.dict(os.environ, {'OPENAI_CONVERSIONS_ENDPOINT': 'http://127.0.0.1:9/v1/events'}), \
                patch.object(oc, 'BACKOFF_BASE', 0.5), patch.object(oc, 'MAX_ATTEMPTS', 2):
            oc.track('signup', 12, 'u@example.com')
            t0 = time.time()
            oc.shutdown(0.3)
            self.assertLess(time.time() - t0, 1.0)

    def test_check_command_uses_validate_only(self):
        self.assertEqual(oc._check(), 0)
        self.assertIs(self.fake.requests[-1]['body']['validate_only'], True)
        with patch.dict(os.environ, ENV_OFF):
            self.assertEqual(oc._check(), 2)
        self.fake.script = [(400, {})]
        self.assertEqual(oc._check(), 1)


class HooksTest(unittest.TestCase):
    """Where the milestones come from. `track` is mocked: these check WHEN it is called, not delivery."""

    def setUp(self):
        self.env = patch.dict(os.environ, {'OPENAI_CONVERSIONS_API_KEY': 'k', 'OPENAI_PIXEL_ID': 'p', 'RADAR_DEMO': '',
                                           'SESSION_SECRET': 'test-secret'})
        self.env.start()
        oc.install_order_hooks()
        oc.flush(5)
        oc._reset_for_tests()                # user ids repeat across tests' fresh databases
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        # A real file database with a normal pool: the check runs on the worker thread with its own connection
        # (an in-memory StaticPool would share ONE connection between the two threads).
        self.engine = create_engine(f'sqlite:///{self.tmp.name}/h.db', connect_args={'check_same_thread': False},
                                    future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False, future=True)()
        self.user = User(email='trader@example.com', name='T', household_id=1)
        self.db.add(self.user)
        self.db.commit()
        self.track = patch.object(oc, 'track').start()

    def tearDown(self):
        patch.stopall()
        self.env.stop()
        oc.flush(5)
        self.db.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def _order(self, mode='paper', status='open', sim=0, source='signal', commit=True):
        o = Order(user_id=self.user.id, symbol='X', side='LONG', qty=1, entry=100.0, stop=99.0,
                  mode=mode, sim=sim, status=status, source=source)
        self.db.add(o)
        if commit:
            self.db.commit()
        return o

    def _kinds(self):
        oc.flush(5)                       # the first-trade check runs on the worker thread, after the commit
        return [c.args[0] for c in self.track.call_args_list]

    def test_two_orders_opened_in_one_commit_still_count_as_the_first_trade(self):
        # The engine's first pass of the day can open several paper trades and commit once (reviewer probe).
        self._order('paper', commit=False)
        self._order('paper', commit=False)
        self.db.commit()
        self.assertEqual(self._kinds(), ['first_paper_trade'])
        self.assertEqual(self.track.call_args.args[1:], (self.user.id, 'trader@example.com'))

    def test_only_a_trade_that_actually_opened_counts(self):
        o = self._order('live', status='awaiting')        # semi ticket not confirmed yet
        self._order('live', status='rejected')
        self._order('live', status='cancelled')
        self._order('live', status='pending')             # working, not filled
        self.assertEqual(self._kinds(), [])
        o.status = 'open'                                 # now it filled
        self.db.commit()
        self.assertEqual(self._kinds(), ['first_live_trade'])

    def test_first_paper_and_first_live_once_each(self):
        self._order('paper')
        self._order('paper')
        a = self._order('live', status='pending')
        a.status = 'open'
        self.db.commit()
        a.status = 'closed'
        self.db.commit()
        self._order('live')
        self.assertEqual(sorted(self._kinds()), ['first_live_trade', 'first_paper_trade'])

    def test_a_row_inserted_already_closed_counts_as_opened(self):
        self._order('paper', status='closed')
        self.assertEqual(self._kinds(), ['first_paper_trade'])

    def test_practice_rows_and_trades_placed_in_the_fyers_app_do_not_count(self):
        self._order('paper', sim=1)
        self._order('live', source='fyers')               # adopted from the FYERS app (one book), not placed here
        self.assertEqual(self._kinds(), [])
        self._order('paper')
        self.assertEqual(self._kinds(), ['first_paper_trade'])

    def test_rolled_back_transaction_sends_nothing_and_the_next_commit_still_counts(self):
        self._order('live', commit=False)
        self.db.flush()
        self.db.rollback()
        self.assertEqual(self._kinds(), [])
        self._order('live')
        self.assertEqual(self._kinds(), ['first_live_trade'])

    def test_savepoint_rollback_only_drops_its_own_rows(self):
        sp = self.db.begin_nested()
        self._order('live', commit=False)
        self.db.flush()
        sp.rollback()
        self.db.commit()
        self.assertEqual(self._kinds(), [])               # the only opened row was rolled back
        self._order('paper', commit=False)
        self.db.flush()
        sp = self.db.begin_nested()
        self._order('live', commit=False)
        self.db.flush()
        sp.rollback()                                     # must not wipe the paper trade queued before it
        self.db.commit()
        self.assertEqual(self._kinds(), ['first_paper_trade'])

    def test_off_means_no_events(self):
        with patch.dict(os.environ, {'OPENAI_PIXEL_ID': ''}):
            self._order('paper')
            self.assertEqual(self._kinds(), [])

    def test_signup_only_on_first_login(self):
        from server.auth import upsert_user
        with patch('server.notifications.notify_new_signup'):
            u = upsert_user(self.db, {'sub': 'g-1', 'email': 'New@Example.com', 'name': 'New User'})
            upsert_user(self.db, {'sub': 'g-1', 'email': 'new@example.com', 'name': 'New User'})
        self.assertEqual(self._kinds(), ['signup'])
        self.assertEqual(self.track.call_args.args[1:], (u.id, 'new@example.com'))

    def test_broker_login_first_and_daily(self):
        from server.routers.brokers import _track_broker_login
        _track_broker_login(self.user, True)
        _track_broker_login(self.user, False)
        self.assertEqual(self._kinds(), ['broker_connected', 'broker_daily_login', 'broker_daily_login'])
        self.assertRegex(self.track.call_args.kwargs['dedup_key'], r'^\d{8}$')


class CommitPathTest(unittest.TestCase):
    """The first-trade check must never run on the committing thread (e.g. the live-fill commit right before the
    protective stop is placed): after_commit only enqueues; the worker does the query on its own connection."""

    def setUp(self):
        import tempfile

        from sqlalchemy.pool import QueuePool
        self.env = patch.dict(os.environ, {'OPENAI_CONVERSIONS_API_KEY': 'k', 'OPENAI_PIXEL_ID': 'p', 'RADAR_DEMO': '',
                                           'SESSION_SECRET': 'test-secret'})
        self.env.start()
        oc.install_order_hooks()
        oc._reset_for_tests()
        self.tmp = tempfile.TemporaryDirectory()
        # ONE pooled connection, no overflow: if after_commit asked the pool for a second one it would block 3 s.
        self.engine = create_engine(f'sqlite:///{self.tmp.name}/t.db', poolclass=QueuePool, pool_size=1,
                                    max_overflow=0, pool_timeout=3, connect_args={'check_same_thread': False})
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False)()
        self.user = User(email='p@example.com', name='P', household_id=1)
        self.db.add(self.user)
        self.db.commit()
        self.track = patch.object(oc, 'track').start()
        self.checks = []
        real = oc._first_trade_check
        self.thread_of_check = []

        def spy(*a, **k):
            self.thread_of_check.append(threading.current_thread().name)
            return real(*a, **k)
        patch.object(oc, '_first_trade_check', spy).start()

    def tearDown(self):
        oc.flush(5)
        patch.stopall()
        self.env.stop()
        self.db.close()
        self.engine.dispose()
        self.tmp.cleanup()
        oc._reset_for_tests()

    def _open(self, mode='paper'):
        self.db.add(Order(user_id=self.user.id, symbol='X', side='LONG', qty=1, mode=mode, sim=0, status='open'))
        t0 = time.time()
        self.db.commit()
        return time.time() - t0

    def test_commit_never_waits_on_the_pool_and_the_check_runs_on_the_worker(self):
        held = self.db.connection()           # the session holds the only pooled connection through the commit
        self.assertIsNotNone(held)
        self.assertLess(self._open(), 0.5)
        self.assertTrue(oc.flush(10))
        self.assertEqual([c.args[0] for c in self.track.call_args_list], ['first_paper_trade'])
        self.assertEqual(self.thread_of_check, ['openai-conversions'])

    def test_known_users_skip_the_check(self):
        self._open()
        oc.flush(10)
        for _ in range(3):
            self._open()
        oc.flush(10)
        self.assertEqual(len(self.thread_of_check), 1)   # (user, paper) is known to have an opened trade
        self._open('live')
        oc.flush(10)
        self.assertEqual([c.args[0] for c in self.track.call_args_list], ['first_paper_trade', 'first_live_trade'])

    def test_two_commits_before_the_worker_runs_still_give_one_event(self):
        gate = threading.Event()
        real = oc._process_check

        def slow(job):                                   # the worker is busy until both commits have landed
            gate.wait(5)
            real(job)
        with patch.object(oc, '_process_check', slow):
            self.assertLess(self._open(), 0.5)
            self.assertLess(self._open(), 0.5)
            gate.set()
            oc.flush(10)
        self.assertEqual([c.args[0] for c in self.track.call_args_list], ['first_paper_trade'])

    def _pending(self):
        o = Order(user_id=self.user.id, symbol='Y', side='LONG', qty=1, mode='paper', sim=0, status='pending')
        self.db.add(o)
        self.db.commit()
        return o.id

    def test_lower_id_row_opened_and_noted_during_the_check_is_still_reported(self):
        low = self._pending()                            # placed earlier, fills later -> the LOWER id
        real = oc._first_trade_check
        fired = []

        def racing(*a, **k):
            if not fired:                                # just before the MIN query, the earlier order fills
                fired.append(1)
                s2 = sessionmaker(bind=self.engine, autoflush=False)()
                s2.get(Order, low).status = 'open'
                s2.commit()                              # after_commit notes `low` while the check is running
                s2.close()
            return real(*a, **k)
        with patch.object(oc, '_first_trade_check', racing):
            self._open()                                 # the higher id opens first and queues the check
            oc.flush(10)
        self.assertEqual([c.args[0] for c in self.track.call_args_list], ['first_paper_trade'])

    def test_lower_id_row_noted_only_after_the_check_is_still_reported(self):
        low = self._pending()
        real = oc._first_trade_check
        fired = []

        def racing(*a, **k):
            if not fired:                                # the fill is in the DB, but its after_commit has not run yet
                fired.append(1)
                with self.engine.begin() as c:
                    c.exec_driver_sql("UPDATE orders SET status='open' WHERE id=?", (low,))
            return real(*a, **k)
        with patch.object(oc, '_first_trade_check', racing):
            self._open()
            oc.flush(10)
        self.assertEqual(self.track.call_args_list, [])  # verdict so far: someone else's row
        o = self.db.get(Order, low)                      # ...now that commit's after_commit notes it
        self.db.expire(o)
        o.status = 'pending'
        o.status = 'open'
        self.db.commit()
        oc.flush(10)
        self.assertEqual([c.args[0] for c in self.track.call_args_list], ['first_paper_trade'])

    def test_a_failing_check_never_reaches_the_committing_code(self):
        with patch.object(oc, '_first_trade_check', side_effect=RuntimeError('db down')):
            self.assertLess(self._open(), 0.5)
            oc.flush(10)
        self.assertEqual(self.track.call_args_list, [])
        self._open()                                     # not marked known: the next opened trade checks again, with
        oc.flush(10)                                     # both noted rows -> the milestone is reported after all
        self.assertEqual([c.args[0] for c in self.track.call_args_list], ['first_paper_trade'])


class PrivacyTextTest(unittest.TestCase):
    def test_public_faq_says_what_is_sent(self):
        from pathlib import Path
        web = Path(__file__).resolve().parents[1] / 'web'
        for name in ('src/faq.json', 'index.html', 'public/llms-full.txt'):
            t = ' '.join((web / name).read_text(encoding='utf-8').split())
            self.assertIn('OpenAI (its Ads Conversions API)', t, name)
            self.assertIn('first paper trade and its first live trade actually open (fill)', t, name)
            self.assertIn('a pseudonymous id (a keyed hash of your Rockstar Radar user id)', t, name)
            self.assertIn('It never carries your name, IP address, prices, quantities, P&L, capital, tokens or broker '
                          'ids.', t, name)


class ReadyzTest(unittest.TestCase):
    def test_readyz_reports_conversions_state_without_secrets(self):
        from server import main, scanners
        with patch.object(scanners, 'SCANNER_HOST', ''), \
                patch.dict(os.environ, {'OPENAI_CONVERSIONS_API_KEY': 'secret-key-x', 'OPENAI_PIXEL_ID': 'pix-y'}):
            r = main.readyz()
        self.assertTrue(r['ready'])
        self.assertEqual(r['openai_conversions'], {'state': 'ok'})     # public endpoint: state only, no counters
        self.assertNotIn('secret-key-x', json.dumps(r))
        self.assertNotIn('pix-y', json.dumps(r))
        with patch.object(scanners, 'SCANNER_HOST', ''), patch.dict(os.environ, ENV_OFF):
            self.assertEqual(main.readyz(), {'ready': True})


class SiteVerificationTest(unittest.TestCase):
    def test_tags_from_env_and_injection_refused(self):
        from server.main import _verification_tags
        with patch.dict(os.environ, {'SITE_VERIFICATION_GOOGLE': 'abc_DEF-123', 'SITE_VERIFICATION_BING': 'F00D',
                                     'SITE_VERIFICATION_YANDEX': '"><script>x</script>'}):
            tags = _verification_tags()
        self.assertIn('<meta name="google-site-verification" content="abc_DEF-123" />', tags)
        self.assertIn('<meta name="msvalidate.01" content="F00D" />', tags)
        self.assertNotIn('yandex', tags)
        self.assertNotIn('<script', tags)
        with patch.dict(os.environ, {'SITE_VERIFICATION_GOOGLE': '', 'SITE_VERIFICATION_BING': '',
                                     'SITE_VERIFICATION_YANDEX': ''}):
            self.assertEqual(_verification_tags(), '')

    def test_app_shell_carries_the_tags(self):
        import tempfile
        from pathlib import Path

        from server.main import _app_shell
        with tempfile.TemporaryDirectory() as d:
            idx = Path(d) / 'index.html'
            idx.write_text('<html><head><title>x</title></head><body></body></html>', encoding='utf-8')
            with patch.dict(os.environ, {'SITE_VERIFICATION_GOOGLE': 'tok123'}):
                r = _app_shell(idx)
            self.assertIn(b'<meta name="google-site-verification" content="tok123" /></head>', r.body)
            self.assertIn('no-store', r.headers['cache-control'])


if __name__ == '__main__':
    unittest.main()
