"""Decision log (server/decision_log.py): every decision is recorded with its context - and recording can never
change, break or roll back a trade action. Uses the existing harnesses: tests/test_semi_signal_withdrawn.py (ticket
confirm / skip / edit), tests/test_auto_verdicts.py (ticket_shown), tests/test_one_book.py's fake FYERS (adopt /
merge) and tests/test_stop_suggestion.py (manual order)."""
import asyncio
import json
import unittest
from tests.session_clock import in_session, pin_in_session   # Confirm of an ORB ticket: inside the session
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server import decision_log as dl
from server import order_engine as oe, scanners
from server.models import Base, DecisionLog, Household, Order, Settings, User
from server.routers import trading
from tests import test_auto_verdicts as tav
from tests import test_one_book as tob
from tests import test_semi_signal_withdrawn as tsw
from tests import test_stop_suggestion as tss


def logs(db, kind=None):
    db.expire_all()
    q = db.query(DecisionLog).order_by(DecisionLog.id)
    return [r for r in q.all() if kind is None or r.kind == kind]


def mem_db():
    eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, future=True)()


class WriterTest(unittest.TestCase):
    """The writer never raises, never rolls back the caller, and logs only what was committed."""
    def setUp(self):
        self.db = mem_db()
        self.o = Order(user_id=1, symbol='NSE:AAA-EQ', side='LONG', qty=5, entry=100.0, stop=98.0, status='pending',
                       mode='paper', source='auto')
        self.db.add(self.o); self.db.commit()

    def test_a_record_is_written_only_after_the_callers_commit_with_the_orders_fields(self):
        self.o.qty = 7
        dl.record(self.db, user_id=1, kind='fill', order=self.o, data={'price': 100.0})
        self.assertFalse(self.db.new)                         # nothing was added to the caller's session
        self.assertIn(self.o, self.db.dirty)                  # ...and it was not flushed
        self.assertEqual(logs(mem_db()), [])
        self.db.commit()
        (r,) = logs(self.db)
        self.assertEqual((r.user_id, r.order_id, r.symbol, r.strategy, r.kind, r.mode, r.sim),
                         (1, self.o.id, 'AAA', 'orb', 'fill', 'paper', 0))
        self.assertEqual(r.data, {'price': 100.0})
        self.assertRegex(r.day, r'^\d{4}-\d\d-\d\d$')
        self.assertEqual(self.db.get(Order, self.o.id).qty, 7)

    def test_a_new_row_gets_its_order_id_although_it_had_none_when_recorded(self):
        n = Order(user_id=1, symbol='BBB', side='SHORT', qty=1, entry=10.0, stop=11.0, mode='live', sim=0,
                  source='auto_smc')
        self.db.add(n)
        dl.record(self.db, user_id=1, kind='ticket_shown', order=n)
        self.assertIsNone(n.id)                               # recording did not flush the caller's session
        self.db.commit()
        (r,) = logs(self.db)
        self.assertEqual((r.order_id, r.strategy, r.mode), (n.id, 'smc', 'live'))

    def test_a_failing_insert_never_raises_and_never_rolls_back_the_caller(self):
        self.o.qty = 9
        dl.record(self.db, user_id=1, kind='fill', order=self.o)
        with patch.object(dl, 'Session', side_effect=RuntimeError('database is down')):
            self.db.commit()                                  # must not raise
        self.db.expire_all()
        self.assertEqual(self.db.get(Order, self.o.id).qty, 9)   # the caller's change is saved
        self.assertEqual(logs(self.db), [])
        self.o.qty = 11; self.db.commit()                     # the session is fully usable afterwards
        self.assertEqual(self.db.get(Order, self.o.id).qty, 11)

    def test_a_failing_insert_statement_is_swallowed_too(self):
        from sqlalchemy import text
        self.db.execute(text('DROP TABLE decision_log')); self.db.commit()
        self.o.qty = 3
        dl.record(self.db, user_id=1, kind='exit', order=self.o)
        self.db.commit()
        with patch('server.db.engine', self.db.get_bind()):
            dl.record(None, user_id=1, kind='exit', symbol='X')  # the "write now" path fails the same quiet way
        self.db.expire_all()
        self.assertEqual(self.db.get(Order, self.o.id).qty, 3)

    def test_without_a_session_the_row_is_written_at_once_on_the_apps_engine(self):
        with patch('server.db.engine', self.db.get_bind()):
            dl.record(None, user_id=1, kind='manual_order', symbol='NSE:XYZ-EQ', strategy='manual', data={'a': 1})
        (r,) = logs(self.db)
        self.assertEqual((r.symbol, r.strategy, r.kind, r.order_id, r.mode, r.data), ('XYZ', 'manual', 'manual_order', None, None, {'a': 1}))

    def test_a_row_over_the_size_cap_keeps_its_ticket_and_loses_only_the_bulk(self):
        big = [{f'k{i}': 'x' * 40 for i in range(60)} for _ in range(40)]
        dl.record(self.db, user_id=1, kind='ticket_shown', order=self.o, data={'qty': 5, 'signal': {'rows': big}})
        dl.record(self.db, user_id=1, kind='fill', order=self.o, data={'qty': 5, 'signal': {'rvol': 2.0}})
        self.db.commit()
        capped, small = logs(self.db)
        self.assertEqual((capped.data['qty'], capped.data['signal']), (5, {'truncated': True}))
        self.assertGreater(capped.data['truncated_bytes'], dl._DATA_MAX_BYTES)
        self.assertLess(len(json.dumps(capped.data)), 1000)
        self.assertEqual(small.data, {'qty': 5, 'signal': {'rvol': 2.0}})

    def test_a_record_made_inside_a_rolled_back_savepoint_is_not_logged(self):
        dl.record(self.db, user_id=1, kind='ticket_shown', order=self.o)
        try:
            with self.db.begin_nested():
                dl.record(self.db, user_id=1, kind='fill', order=self.o)
                with self.db.begin_nested():
                    dl.record(self.db, user_id=1, kind='exit', order=self.o)       # released, then undone with its parent
                raise ValueError('undo the savepoint')
        except ValueError:
            pass
        with self.db.begin_nested():
            dl.record(self.db, user_id=1, kind='order_edit', order=self.o)         # a savepoint that is kept
        self.db.commit()
        self.assertEqual([r.kind for r in logs(self.db)], ['ticket_shown', 'order_edit'])

    def test_a_record_on_a_session_that_is_closed_without_a_transaction_is_dropped(self):
        s = sessionmaker(bind=self.db.get_bind(), autoflush=False, future=True)()
        self.assertFalse(s.in_transaction())
        dl.record(s, user_id=1, kind='fill', symbol='AAA')
        s.close()                                             # abandoned
        s.add(Order(user_id=1, symbol='LATER', side='LONG', qty=1, entry=1.0, mode='paper')); s.commit()   # re-used
        self.assertEqual(logs(self.db), [])
        dl.record(s, user_id=1, kind='exit', symbol='AAA'); s.commit()
        self.assertEqual([r.kind for r in logs(self.db)], ['exit'])
        s.close()

    def test_a_rolled_back_transaction_drops_its_records(self):
        self.o.status = 'open'
        dl.record(self.db, user_id=1, kind='fill', order=self.o)
        self.db.rollback()
        self.db.commit()
        self.assertEqual(logs(self.db), [])
        dl.record(self.db, user_id=1, kind='exit', order=self.o)      # the next transaction logs normally
        self.db.commit()
        self.assertEqual([r.kind for r in logs(self.db)], ['exit'])

    def test_bad_input_never_raises(self):
        class Boom:
            def __getattr__(self, k):
                raise RuntimeError(k)
        dl.record(self.db, user_id='not a number', kind='fill')
        dl.record(self.db, user_id=1, kind='fill', order=Boom())
        dl.record(Mock(), user_id=1, kind='fill', order=self.o)       # a test double is not a database
        dl.record(self.db, user_id=1, kind='fill', data={'x': float('nan'), 'o': object(), 't': datetime(2026, 1, 1),
                                                         'deep': {'a': [{'b': (1, 2)}]}})
        dl.on_fill(Boom()); dl.on_exit(Mock()); dl.on_exit(None)
        dl.ticket_shown(Mock(), Mock(), Mock()); dl.ticket_withdrawn(self.db, None, 'x')
        dl.fyers_adopt(self.db, None); dl.fyers_merge(self.db, Boom(), 1)
        dl.after('confirm', {'db': self.db}, None); dl.after('edit', None, None)
        self.assertIsNone(dl.before(lambda: 1, (), {}))
        self.db.commit()
        (r,) = logs(self.db)
        self.assertEqual(r.data['x'], None)
        self.assertEqual(r.data['t'], '2026-01-01T00:00:00')
        self.assertEqual(r.data['deep'], {'a': [{'b': [1, 2]}]})

    def test_a_savepoint_release_does_not_write_and_the_outer_rollback_still_undoes_everything(self):
        self.o.qty = 50
        dl.record(self.db, user_id=1, kind='fill', order=self.o)
        with self.db.begin_nested():
            self.db.add(Order(user_id=1, symbol='ZZZ', side='LONG', qty=1, entry=1.0, mode='paper'))
        self.db.rollback()
        self.db.expire_all()
        self.assertEqual(self.db.get(Order, self.o.id).qty, 5)
        self.assertEqual(self.db.query(Order).count(), 1)
        self.assertEqual(logs(self.db), [])


class FillExitTest(unittest.TestCase):
    def setUp(self):
        self.db = mem_db()

    def test_paper_fill_and_exit_are_recorded_and_the_result_is_what_it_was_without_the_log(self):
        def run(db):
            o = Order(user_id=1, symbol='NSE:AAA-EQ', side='LONG', qty=10, entry=100.0, stop=98.0, target=104.0,
                      status='pending', mode='paper', source='manual', order_type='limit')
            db.add(o); db.commit()
            cfg = {'paper_apply_charges': False, 'exit_velocity_governor': False, 'exit_partial_frac': 0,
                   'exit_breakeven_at_r': 0}
            with patch('radar.utils.load_config', return_value=cfg):
                assert oe.process_paper(o, 99.9, cfg); db.commit()
                assert oe.process_paper(o, 104.5, cfg); db.commit()
            db.refresh(o)
            return o, (o.status, o.fill_price, o.exit_price, o.pnl, o.gross_pnl, o.result_r, o.exit_reason, o.charges)
        o, with_log = run(self.db)
        with patch.object(dl, '_build', side_effect=RuntimeError('log is broken')):
            _, broken_log = run(mem_db())
        self.assertEqual(with_log, ('closed', 100.0, 104.0, 40.0, 40.0, 2.0, 'target', 0.0))
        self.assertEqual(broken_log, with_log)                 # a broken log changes nothing
        fill, exit_ = logs(self.db)
        self.assertEqual((fill.kind, fill.order_id, fill.strategy, fill.data['price'], fill.data['qty']),
                         ('fill', o.id, 'manual', 100.0, 10))
        self.assertTrue(fill.data['time'])
        self.assertEqual((exit_.kind, exit_.data['price'], exit_.data['qty'], exit_.data['reason'], exit_.data['pnl']),
                         ('exit', 104.0, 10, 'target', 40.0))
        self.assertIsNotNone(exit_.data['held_sec'])

    def test_a_live_fill_from_the_order_book_is_recorded(self):
        o = Order(user_id=1, symbol='X', side='LONG', qty=10, entry=100.0, stop=95.0, status='pending', mode='live',
                  source='auto', broker_order_id='B1')
        self.db.add(o); self.db.commit()
        self.assertTrue(oe._resolve_entry(o, {'status': 'filled', 'filled_qty': 10, 'traded_price': 100.4}))
        self.db.commit()
        (r,) = logs(self.db, 'fill')
        self.assertEqual((r.mode, r.strategy, r.data['price'], r.data['qty']), ('live', 'orb', 100.4, 10))
        self.assertFalse(oe._resolve_entry(o, {'status': 'pending'}))
        self.db.commit()
        self.assertEqual(len(logs(self.db)), 1)

    def test_a_row_outside_any_session_is_closed_as_before_and_nothing_is_logged(self):
        o = Order(user_id=1, symbol='X', side='LONG', qty=2, entry=100.0, stop=95.0, fill_price=100.0, mode='live')
        oe.mark_closed(o, 110.0, reason='target')
        self.assertEqual((o.status, o.pnl, o.exit_reason), ('closed', 20.0, 'target'))


class TicketShownTest(unittest.TestCase):
    """_place_auto_order (tests/test_auto_verdicts.py harness - borrowed, so its own tests are not run twice)."""
    setUp = tav.AutoVerdictTest.setUp
    verdicts = tav.AutoVerdictTest.verdicts

    def test_an_auto_order_records_the_ticket_and_the_signal_it_was_made_from(self):
        self.rows = [tav.row('AAA', 900, rvol=2.4, score=81, net_rr=1.6, orh=99.5, orl=97.0, reason='retest held'),
                     tav.row('BBB', 800, state='WATCH')]
        self.assertEqual(oe._auto_trade(self.db), 1)
        (o,) = self.db.query(Order).all()
        (r,) = logs(self.db, 'ticket_shown')
        self.assertEqual((r.order_id, r.symbol, r.strategy, r.mode, r.sim, r.day), (o.id, 'AAA', 'orb', 'paper', 0, '2026-12-15'))
        d = r.data
        self.assertEqual((d['side'], d['qty'], d['entry'], d['stop'], d['target'], d['order_type'], d['exec_mode'], d['status']),
                         ('LONG', o.qty, 100.0, 98.0, None, 'limit', 'auto', 'pending'))   # ORB: a LIMIT at its entry (2026-12-19)
        self.assertEqual(d['risk_inr'], round(2.0 * o.qty, 2))
        sig = d['signal']
        self.assertEqual((sig['state'], sig['rvol'], sig['score'], sig['net_rr'], sig['orh'], sig['orl'], sig['reason'],
                          sig['signal_age_sec'], sig['target']), ('RETEST_READY', 2.4, 81, 1.6, 99.5, 97.0, 'retest held', 20, 106.0))
        self.assertIn('slots_left', d['account']); self.assertIn('committed_margin', d['account'])
        self.assertEqual(d['since_open_sec'], 75 * 60)          # 10:30 IST
        self.assertEqual(self.verdicts()['AAA'][0], 'placed')   # the engine's own result is what it was

    def test_a_semi_ticket_is_recorded_as_awaiting_and_a_broken_log_changes_nothing(self):
        self.rows = [tav.row('AAA', 900), tav.row('BBB', 800, side='SHORT', entry=50.0, stop=51.0)]
        with patch.object(oe, '_exec_mode', return_value='semi'), patch('server.notifications.notify_awaiting'):
            made = oe._auto_trade(self.db)
        got = sorted((o.symbol, o.side, o.qty, o.status, o.entry, o.stop, o.target) for o in self.db.query(Order).all())
        shown = logs(self.db, 'ticket_shown')
        self.assertEqual(sorted((r.symbol, r.data['status'], r.data['exec_mode']) for r in shown),
                         [('AAA', 'awaiting', 'semi'), ('BBB', 'awaiting', 'semi')])
        self.assertTrue(all(r.order_id for r in shown))
        # the same pass with the log failing at every call: identical orders
        self.setUp()
        self.rows = [tav.row('AAA', 900), tav.row('BBB', 800, side='SHORT', entry=50.0, stop=51.0)]
        with patch.object(oe, '_exec_mode', return_value='semi'), patch('server.notifications.notify_awaiting'), \
                patch.object(dl, '_build', side_effect=RuntimeError('log is broken')), \
                patch.object(dl, '_ticket', side_effect=RuntimeError('log is broken')):
            self.assertEqual(oe._auto_trade(self.db), made)
        self.assertEqual(sorted((o.symbol, o.side, o.qty, o.status, o.entry, o.stop, o.target)
                                for o in self.db.query(Order).all()), got)
        self.assertEqual(logs(self.db), [])

    def test_a_saved_ticket_stays_on_record_when_the_rest_of_the_pass_is_rolled_back(self):
        kw = dict(side='LONG', qty=1, entry=100.0, stop=99.0, target=None, order_type='market', source='auto',
                  margin_used=None, note='t', sdata={}, cfg={})
        with patch('server.notifications.notify_awaiting'):
            semi = oe._place_auto_order(self.db, self.u, symbol='AAA', exec_mode='semi', signal={'state': 'RETEST_READY'}, **kw)
        auto = oe._place_auto_order(self.db, self.u, symbol='BBB', exec_mode='auto', **kw)      # paper: not saved yet
        self.db.rollback()                                    # e.g. an error later in this user's pass
        self.db.commit()
        self.assertEqual([(o.symbol, o.status) for o in self.db.query(Order).all()], [('AAA', 'awaiting')])
        self.assertEqual([(r.symbol, r.order_id, r.data['signal']) for r in logs(self.db)],
                         [('AAA', semi.id, {'state': 'RETEST_READY'})])
        self.assertIsNotNone(auto)

    def test_an_smc_ticket_records_the_opportunity(self):
        self.opps = [{'symbol': 'NSE:SSS-EQ', 'price': 200.0, 'score': 90, 'zone': 'DISCOUNT', 'turnover_cr': 900,
                      'trade': {'side': 'LONG', 'entry': 200.0, 'stop': 196.0, 'target': 212.0, 'rr': 3.0,
                                'confluence': True, 'in_fresh_ob': True},
                      'structure_break': {'type': 'BOS', 'bias': 'BULLISH', 'time': '2026-12-15T10:05:00+05:30'},
                      'confluence': {'rvol_cum': 1.9}}]
        self.rows = []
        with patch.object(oe, '_exec_mode', return_value='semi'), patch('server.notifications.notify_awaiting'), \
                patch.object(oe, '_account_gate', return_value=(False, '', False)), \
                patch.object(oe, '_smc_after_structure_break', return_value=True):
            made = oe._auto_trade_smc(self.db)
        if not made:
            self.skipTest('the SMC pass did not take this setup under the repo config')
        (r,) = logs(self.db, 'ticket_shown')
        self.assertEqual((r.strategy, r.symbol, r.data['status']), ('smc', 'SSS', 'awaiting'))
        sig = r.data['signal']
        self.assertEqual((sig['score'], sig['zone'], sig['trade']['rr'], sig['structure_break']['type'],
                          sig['confluence']['rvol_cum']), (90, 'DISCOUNT', 3.0, 'BOS', 1.9))


class TicketDecisionTest(unittest.TestCase):
    """Confirm / Skip / edits / engine withdrawal (tests/test_semi_signal_withdrawn.py harness, borrowed)."""
    def setUp(self):
        tsw.SignalWithdrawnTest.setUp(self)
        self.state = {'data_mode': 'live', 'all': [{
            'symbol': 'NSE:GLENMARK-EQ', 'state': 'RETEST_READY', 'underlying_state': 'RETEST_READY', 'side': 'LONG',
            'reason': 'retest held', 'price': 3120.0, 'rvol': 2.1, 'score': 77, 'entry': 3115.45, 'stop': 3057.57}]}
        self.smc = {'opportunities': [{'symbol': 'NSE:GLENMARK-EQ', 'price': 3120.0, 'score': 64, 'zone': 'DISCOUNT',
                                       'trade': {'side': 'LONG', 'rr': 2.2}, 'structure_break': {'type': 'BOS'}}]}
        self.reads = {'radar': 0, 'smc': 0}

        def smc(db, u):
            self.reads['smc'] += 1
            return self.smc
        for p in (patch.object(scanners, 'smc_state', side_effect=smc),
                  patch.object(oe, '_account_gate', return_value=(False, '', False))):
            p.start(); self.addCleanup(p.stop)

    def call(self, fn, **body):
        req = Mock(); req.json = AsyncMock(return_value=body)
        kw = {'request': req} if body or fn in (trading.update_stop, trading.update_target, trading.update_qty,
                                                trading.update_entry, trading.close_order) else {}
        return asyncio.run(fn(self.o.id, user=self.u, db=self.db, **kw))

    def check_context(self, r):
        c = r.data['context']
        self.assertEqual((c['orb']['state'], c['orb']['rvol'], c['orb']['score'], c['orb']['reason']),
                         ('RETEST_READY', 2.1, 77, 'retest held'))
        self.assertEqual((c['smc']['score'], c['smc']['zone'], c['smc']['trade']['rr'], c['smc']['structure_break']['type']),
                         (64, 'DISCOUNT', 2.2, 'BOS'))
        self.assertEqual((c['last_price'], r.data['price']), (3120.0, 3120.0))
        self.assertEqual(c['since_open_sec'], 21 * 60)          # 09:36 IST
        self.assertTrue(c['orb_readable'] and c['smc_readable'])

    def test_confirm_is_recorded_with_the_context_and_the_reply_is_unchanged(self):
        r = self.call(trading.confirm_order)
        self.assertEqual((r['status'], r['qty'], r['stop']), ('pending', 3, 3057.57))
        self.db.refresh(self.o)
        self.assertEqual(self.o.status, 'pending'); self.assertIn('[CONFIRMED]', self.o.note)
        (x,) = logs(self.db)
        self.assertEqual((x.kind, x.order_id, x.symbol, x.strategy, x.mode, x.day),
                         ('ticket_confirmed', self.o.id, 'GLENMARK', 'orb', 'paper', '2026-12-16'))
        self.assertEqual((x.data['qty'], x.data['entry'], x.data['stop'], x.data['status_before'], x.data['status']),
                         (3, 3115.45, 3057.57, 'awaiting', 'pending'))
        self.assertGreater(x.data['secs_since_shown'], 0)
        self.check_context(x)
        self.assertEqual(self.reads['smc'], 1)                  # one SMC read for the log

    def test_a_refused_confirm_records_the_rule_that_refused_it(self):
        self.state = tsw.radar('RISK_FAIL', reason='Nearest-target net R:R 0.33 < 0.5')
        r = self.call(trading.confirm_order)
        self.assertEqual(r.status_code, 409)
        self.db.refresh(self.o)
        self.assertEqual(self.o.status, 'cancelled')
        (x,) = logs(self.db)
        self.assertEqual((x.kind, x.data['http_status'], x.data['status_before'], x.data['status']),
                         ('ticket_refused', 409, 'awaiting', 'cancelled'))
        self.assertIn('withdrawn', x.data['message']); self.assertIn('RISK_FAIL', x.data['message'])
        self.assertEqual(x.data['context']['orb']['state'], 'RISK_FAIL')

    def test_a_confirm_refused_because_the_radar_is_unreadable_is_recorded_without_context(self):
        self.state = {'data_mode': 'offline', 'offline': True}
        r = self.call(trading.confirm_order)
        self.assertEqual(r.status_code, 409)
        self.db.refresh(self.o)
        self.assertEqual(self.o.status, 'awaiting')
        (x,) = logs(self.db)
        self.assertEqual((x.kind, x.data['context']['orb'], x.data['context']['orb_readable'], x.data['price']),
                         ('ticket_refused', None, False, None))
        self.assertEqual(self.reads['smc'], 0)                  # an unreachable scanner is not asked twice

    def test_skip_is_recorded(self):
        r = self.call(trading.skip_order)
        self.assertEqual(r['status'], 'cancelled')
        (x,) = logs(self.db)
        self.assertEqual((x.kind, x.order_id, x.data['status']), ('ticket_skipped', self.o.id, 'cancelled'))
        self.check_context(x)
        self.assertEqual(self.call(trading.skip_order).status_code, 400)     # a second tap: refused, not logged
        self.assertEqual(len(logs(self.db)), 1)

    def test_each_ticket_edit_is_recorded_old_to_new(self):
        with patch.object(trading, '_check_level_side', return_value=None), \
                patch.object(trading, '_ticket_edit_error', return_value=None):
            self.assertEqual(self.call(trading.update_stop, stop=3070.0)['stop'], 3070.0)
            self.assertEqual(self.call(trading.update_qty, qty=2)['qty'], 2)
            self.assertEqual(self.call(trading.update_entry, entry=3110.0)['entry'], 3110.0)
        got = [(x.kind, x.data['field'], x.data['old'], x.data['new']) for x in logs(self.db)]
        self.assertEqual(got, [('ticket_edit', 'stop', 3057.57, 3070.0), ('ticket_edit', 'qty', 3, 2),
                               ('ticket_edit', 'entry', 3115.45, 3110.0), ('ticket_edit', 'order_type', 'market', 'limit')])
        for x in logs(self.db):
            self.check_context(x)
        self.db.refresh(self.o)
        self.assertEqual((self.o.status, self.o.stop, self.o.qty, self.o.entry, self.o.order_type),
                         ('awaiting', 3070.0, 2, 3110.0, 'limit'))

    def test_a_refused_edit_changes_nothing_and_logs_nothing(self):
        r = self.call(trading.update_stop, stop='abc')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(logs(self.db), [])

    def test_edits_and_the_close_of_an_open_position_are_recorded(self):
        self.o.status, self.o.fill_price, self.o.filled_at = 'open', 3115.45, datetime.utcnow() - timedelta(minutes=5)
        self.db.commit()
        with patch.object(trading, '_check_level_side', return_value=None), \
                patch('radar.utils.load_config', return_value={'paper_apply_charges': False}):
            self.assertEqual(self.call(trading.update_stop, stop=3100.0)['stop'], 3100.0)
            self.assertEqual(self.call(trading.update_target, target=3200.0)['target'], 3200.0)
            r = self.call(trading.close_order)
        self.assertEqual((r['status'], r['exit_price'], r['pnl'], r['exit_reason']), ('closed', 3120.0, 13.65, 'manual'))
        got = [(x.kind, x.data.get('field'), x.data.get('old'), x.data.get('new')) for x in logs(self.db)]
        self.assertEqual(got, [('order_edit', 'stop', 3057.57, 3100.0), ('order_edit', 'target', None, 3200.0),
                               ('exit', None, None, None), ('order_close', None, None, None)])
        exit_, close = logs(self.db)[2:]
        self.assertEqual((exit_.data['price'], exit_.data['reason'], exit_.data['pnl'], exit_.data['qty']),
                         (3120.0, 'manual', 13.65, 3))
        self.assertEqual((close.data['ok'], close.data['status_before'], close.data['unrealized_at_context']),
                         (True, 'open', 13.65))
        self.check_context(close)

    def test_cancel_of_a_working_order_is_recorded(self):
        self.o.status = 'pending'; self.db.commit()
        self.assertEqual(asyncio.run(trading.cancel_order(self.o.id, user=self.u, db=self.db))['status'], 'cancelled')
        (x,) = logs(self.db)
        self.assertEqual((x.kind, x.data['ok'], x.data['status_before'], x.data['status']),
                         ('order_cancel', True, 'pending', 'cancelled'))

    def test_the_engines_withdrawal_is_recorded_with_its_reason_and_the_signal_row(self):
        self.state = tsw.radar('RISK_FAIL', reason='Nearest-target net R:R 0.33 < 0.5')
        self.state['all'][0]['price'] = 3099.0
        self.assertEqual(oe._expire_awaiting(self.db), 1)
        self.db.refresh(self.o)
        self.assertEqual((self.o.status, self.o.exit_reason), ('cancelled', 'withdrawn'))
        (x,) = logs(self.db)
        self.assertEqual((x.kind, x.order_id, x.strategy), ('ticket_withdrawn', self.o.id, 'orb'))
        self.assertIn('signal withdrawn before confirmation', x.data['reason']); self.assertIn('RISK_FAIL', x.data['reason'])
        self.assertEqual((x.data['signal']['state'], x.data['last_price']), ('RISK_FAIL', 3099.0))
        self.assertGreater(x.data['secs_since_shown'], 0)
        self.assertEqual(self.reads['smc'], 0)                  # the engine fetched nothing for the log

    def test_a_ticket_left_alone_logs_nothing(self):
        self.assertEqual(oe._expire_awaiting(self.db), 0)
        self.assertEqual(logs(self.db), [])

    def test_with_the_log_broken_every_action_gives_the_same_reply_and_row(self):
        def run():
            out = []
            with patch.object(trading, '_check_level_side', return_value=None), \
                    patch.object(trading, '_ticket_edit_error', return_value=None):
                out.append(self.call(trading.update_stop, stop=3070.0)['stop'])
                out.append(self.call(trading.update_qty, qty=2)['qty'])
                r = self.call(trading.confirm_order)
                out.append((r['status'], r['qty'], r['stop'], r['entry']))
            self.db.refresh(self.o)
            return out, (self.o.status, self.o.qty, self.o.stop, self.o.entry, self.o.note)
        ok = run()
        self.assertEqual(len(logs(self.db)), 3)
        self.setUp()
        with patch.object(dl, 'before', side_effect=lambda *a: None), \
                patch.object(dl, '_build', side_effect=RuntimeError('log is broken')), \
                patch.object(dl, 'context', side_effect=RuntimeError('log is broken')):
            self.assertEqual(run(), ok)
        self.setUp()
        with patch.object(dl, '_build', side_effect=RuntimeError('log is broken')), \
                patch.object(dl, 'context', side_effect=RuntimeError('log is broken')):
            self.assertEqual(run(), ok)
        self.assertEqual(logs(self.db), [])


class ManualOrderTest(unittest.TestCase):
    """place_order (tests/test_stop_suggestion.py harness, borrowed)."""
    setUp = tss.ManualSizeFromFyersTest.setUp
    post = tss.ManualSizeFromFyersTest.post
    OK = tss.ManualSizeFromFyersTest.OK

    def test_a_manual_order_is_recorded_with_its_form_values_and_context(self):
        st = {'data_mode': 'live', 'all': [{'symbol': 'NSE:BHARTIARTL-EQ', 'state': 'WATCH', 'price': 1996.0, 'rvol': 1.3}]}
        with patch.object(scanners, 'radar_state', return_value=st), \
                patch.object(scanners, 'smc_state', return_value={'opportunities': []}):
            code, out = self.post(100, 1975.0, self.OK)
        self.assertEqual(code, 200, out)
        self.assertEqual((out['qty'], out['mode'], out['status']), (100, 'live', 'pending'))
        self.assertEqual(self.placed[0]['qty'], 100)
        (x,) = logs(self.db)
        self.assertEqual((x.kind, x.order_id, x.symbol, x.strategy, x.mode), ('manual_order', out['id'], 'BHARTIARTL', 'manual', 'live'))
        self.assertEqual(x.data['form'], {'symbol': 'NSE:BHARTIARTL-EQ', 'side': 'LONG', 'qty': 100, 'entry': 1997.0,
                                          'stop': 1975.0, 'target': None, 'order_type': 'market', 'source': 'manual',
                                          'note': None})
        self.assertEqual((x.data['risk_inr'], x.data['margin_used']), (2200.0, 40020.0))
        c = x.data['context']
        self.assertEqual((c['orb']['state'], c['orb']['rvol'], c['smc'], c['last_price'], c['smc_readable']),
                         ('WATCH', 1.3, None, 1996.0, True))

    def test_a_refused_manual_order_logs_nothing_and_is_refused_as_before(self):
        with patch.object(scanners, 'radar_state', return_value={}), patch.object(scanners, 'smc_state', return_value={}):
            code, err = self.post(1000, 1975.0, self.OK)
        self.assertEqual(code, 400)
        self.assertEqual(self.placed, [])
        self.assertEqual(logs(self.db), [])


class FyersBookTest(tob.OneBookTest):
    """Adopt / merge against the fake FYERS (tests/test_one_book.py harness)."""
    def test_a_position_opened_in_fyers_is_recorded_when_the_platform_adopts_it(self):
        self.seed_atr('Y')
        self.fy.manual(tob.Y, tob.BUY, 20, 100.0)
        self.passes(4)
        (r,) = self.fyers_rows('Y')
        self.assertEqual((r.status, r.qty, r.fill_price, r.source), ('open', 20, 100.0, 'fyers'))
        (x,) = logs(self.db, 'fyers_adopt')
        self.assertEqual((x.order_id, x.symbol, x.strategy, x.mode), (r.id, 'Y', 'fyers', 'live'))
        self.assertEqual((x.data['side'], x.data['qty'], x.data['avg_price'], x.data['stop']), ('LONG', 20, 100.0, r.init_stop))
        self.assertEqual([(f['filled_qty'], f['traded_price'], f['side']) for f in x.data['entry_fills']], [(20, 100.0, 1)])
        self.assertEqual(x.data['context']['last_price'], 100.0)
        self.assertIsNone(x.data['context']['orb']); self.assertIn('book-sync', x.data['context']['radar'])
        self.assertEqual(logs(self.db, 'fill'), [])              # an adoption is its own record, not a fill

    def test_shares_added_in_fyers_are_recorded_when_merged_and_the_row_is_what_it_was(self):
        o = self.open_app_long(qty=3, stop=95.0, target=110.0)
        self.fy.manual(tob.X, tob.BUY, 50, 101.0)
        self.passes(4)
        r = self.row(o)
        self.assertEqual((r.status, r.qty, oe._remaining(r)), ('open', 53, 53))
        # the added shares' own fills (audit L-B, 2026-12-18), not FYERS's netAvg rounded to the paisa
        self.assertAlmostEqual(r.fill_price, (3 * 100 + 50 * 101) / 53)
        (x,) = logs(self.db, 'fyers_merge')
        self.assertEqual((x.order_id, x.strategy, x.data['added'], x.data['held_before'], x.data['qty'], x.data['at_close']),
                         (o.id, 'orb', 50, 3, 53, False))
        self.assertAlmostEqual(x.data['avg_price'], r.fill_price)
        self.assertEqual(x.data['avg_price_before'], 100.0)
        self.assertEqual([(f['filled_qty'], f['traded_price']) for f in x.data['user_orders']], [(50, 101.0)])
        kinds = [k.kind for k in logs(self.db)]
        self.assertEqual(kinds, ['ticket_shown', 'fill', 'fyers_merge'])
        shown, fill = logs(self.db)[:2]
        self.assertEqual((shown.order_id, shown.data['exec_mode'], shown.mode, fill.data['price'], fill.data['qty']),
                         (o.id, 'auto', 'live', 100.0, 3))


class ExportTest(unittest.TestCase):
    def setUp(self):
        from server.routers import decision_log as route
        self.route = route
        self.db = mem_db()
        self.me, self.other = User(id=1, email='a@x', name='A', household_id=1), User(id=2, email='b@x', name='B', household_id=1)
        self.db.add_all([self.me, self.other])
        for i, (uid, day, kind) in enumerate([(1, '2026-12-15', 'ticket_shown'), (1, '2026-12-16', 'ticket_shown'),
                                              (1, '2026-12-16', 'fill'), (2, '2026-12-16', 'fill'),
                                              (1, '2026-12-17', 'exit')]):
            self.db.add(DecisionLog(user_id=uid, day=day, kind=kind, order_id=10 + i, symbol='AAA', strategy='orb',
                                    mode='live', sim=0, at=datetime(2026, 12, 16, 4, i), data={'n': i}))
        self.db.commit()

    def get(self, **kw):
        args = dict(from_='', to='', kind='', order_id=None, page=1, page_size=500)
        args.update(kw)
        with patch.object(self.route, 'now_ist', return_value=datetime(2026, 12, 16, 10, 0, tzinfo=IST)):
            return self.route.export(user=self.me, db=self.db, **args)

    def test_own_rows_only_for_the_days_asked_oldest_first(self):
        r = self.get(from_='2026-12-15', to='2026-12-16')
        self.assertEqual((r['total'], r['from'], r['to']), (3, '2026-12-15', '2026-12-16'))
        self.assertEqual([(i['user_id'], i['day'], i['kind'], i['data']['n']) for i in r['items']],
                         [(1, '2026-12-15', 'ticket_shown', 0), (1, '2026-12-16', 'ticket_shown', 1), (1, '2026-12-16', 'fill', 2)])
        self.assertEqual(set(r['items'][0]), {'id', 'at', 'day', 'user_id', 'order_id', 'symbol', 'strategy', 'kind',
                                              'mode', 'sim', 'data'})
        json.dumps(r)

    def test_defaults_to_today_and_filters_and_pages(self):
        self.assertEqual([i['data']['n'] for i in self.get()['items']], [1, 2])
        self.assertEqual([i['data']['n'] for i in self.get(from_='2026-12-17')['items']], [4])
        self.assertEqual([i['data']['n'] for i in self.get(kind='fill, exit', from_='2026-12-15', to='2026-12-17')['items']], [2, 4])
        self.assertEqual([i['data']['n'] for i in self.get(order_id=11)['items']], [1])
        p2 = self.get(from_='2026-12-15', to='2026-12-17', page=2, page_size=3)
        self.assertEqual((p2['total'], p2['pages'], [i['data']['n'] for i in p2['items']]), (4, 2, [4]))

    def test_bad_dates_are_refused(self):
        self.assertEqual(self.get(from_='yesterday').status_code, 400)
        self.assertEqual(self.get(from_='2026-12-17', to='2026-12-16').status_code, 400)

    def test_the_route_is_read_only_and_needs_a_login_and_the_wrapped_handlers_keep_their_parameters(self):
        from fastapi.testclient import TestClient
        from server.auth import require_user
        from server.db import get_db
        from server.main import app
        c = TestClient(app)
        self.assertEqual(c.get('/api/decision-log').status_code, 401)
        self.assertEqual(c.post('/api/decision-log').status_code, 405)
        self.assertEqual(c.post('/api/orders/1/confirm').status_code, 401)      # its own dependencies, not *args
        app.dependency_overrides[require_user] = lambda: self.me
        app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        with patch.object(self.route, 'now_ist', return_value=datetime(2026, 12, 16, 10, 0, tzinfo=IST)):
            r = c.get('/api/decision-log?from=2026-12-15&to=2026-12-17&page_size=2&page=2')
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.json()['total'], [i['data']['n'] for i in r.json()['items']]), (4, [2, 4]))
        self.assertEqual(c.get('/api/decision-log?page_size=999999').status_code, 422)
        # a wrapped trading handler through the real app: same reply as before, and the decision is logged
        o = Order(user_id=1, symbol='NSE:AAA-EQ', side='LONG', qty=1, entry=100.0, stop=99.0, status='awaiting',
                  mode='paper', source='auto')
        self.db.add(o); self.db.commit()
        with patch.object(scanners, 'radar_state', return_value={'offline': True}):
            r = c.post(f'/api/orders/{o.id}/skip')
            self.assertEqual((r.status_code, r.json()['status']), (200, 'cancelled'))
            self.assertEqual(c.post('/api/orders/999/skip').status_code, 404)
            self.assertEqual(c.post(f'/api/orders/{o.id}/stop', json={'stop': 'x'}).status_code, 400)
        self.assertEqual([(x.kind, x.order_id) for x in logs(self.db, 'ticket_skipped')], [('ticket_skipped', o.id)])


class EndToEndTest(unittest.TestCase):
    """A semi ticket from the engine to its exit, exported and joined - the real rows, not hand-made ones."""
    setUp = tav.AutoVerdictTest.setUp

    def test_shown_confirmed_filled_closed_then_exported_and_joined(self):
        from server.routers import decision_log as route
        self.rows = [tav.row('AAA', 900, rvol=2.4, score=81)]
        with patch.object(oe, '_exec_mode', return_value='semi'), patch('server.notifications.notify_awaiting'):
            self.assertEqual(oe._auto_trade(self.db), 1)
        (o,) = self.db.query(Order).all()
        with patch.object(oe, '_account_gate', return_value=(False, '', False)):
            r = asyncio.run(trading.confirm_order(o.id, user=self.u, db=self.db))
        self.assertEqual(r['status'], 'pending')
        # an ORB limit fills in paper only when the price trades THROUGH it (2026-12-19; a print at 100.0 is not enough)
        self.assertTrue(oe.process_paper(o, 99.95, tav.CFG)); self.db.commit()
        oe.mark_closed(o, 103.0, reason='square_off'); self.db.commit()
        with patch.object(route, 'now_ist', return_value=tav.NOW):
            out = route.export(user=self.u, db=self.db, from_='', to='', kind='', order_id=None, page=1, page_size=500)
        self.assertEqual([i['kind'] for i in out['items']], ['ticket_shown', 'ticket_confirmed', 'fill', 'exit'])
        self.assertEqual({i['order_id'] for i in out['items']}, {o.id})
        j = dl.join_day(json.loads(json.dumps(out['items'])))
        (t,), (p,) = j['tickets'], j['positions']
        self.assertEqual((t['decision'], t['exec_mode'], t['side'], t['shown']['qty'], t['signal']['rvol'],
                          t['context']['orb']['score'], t['fill_price'], t['exit_reason']),
                         ('confirmed', 'semi', 'LONG', o.qty, 2.4, 81, 100.0, 'square_off'))
        self.assertIsNotNone(t['decide_secs']); self.assertIsNotNone(t['fill_secs']); self.assertIsNotNone(t['hold_secs'])
        self.db.refresh(o)
        self.assertEqual((p['opened_via'], p['side'], p['entry_price'], p['qty'], p['exit_price'], p['pnl']),
                         ('ticket', 'LONG', 100.0, o.qty, 103.0, o.pnl))


class Slow(BaseException):
    """Not an Exception: what a worker must survive."""


class WriterThreadTest(unittest.TestCase):
    """The real arrangement (a database with its own connections -> the writer THREAD): nothing slow, hung or broken
    in the log can add time to a commit, a reply or a broker call."""
    def setUp(self):
        import os, tempfile
        self.assertTrue(dl.flush(10))
        d = tempfile.mkdtemp(dir=os.environ.get('TMPDIR') or None)
        self.eng = create_engine(f'sqlite:///{d}/log.db', connect_args={'check_same_thread': False}, future=True)
        Base.metadata.create_all(self.eng)
        self.assertFalse(dl._inline(self.eng))                # this engine goes through the thread
        self.db = sessionmaker(bind=self.eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='w@example.test', name='W', trading_mode='paper'); self.db.add(self.u)
        self.db.flush()
        self.db.add(Settings(user_id=self.u.id, data={'capital_inr': 1000000, 'risk_pct': 0.1}))
        self.o = Order(user_id=self.u.id, symbol='NSE:AAA-EQ', side='LONG', qty=3, entry=100.0, stop=98.0,
                       status='awaiting', mode='paper', source='auto', order_type='market')
        self.db.add(self.o); self.db.commit()
        self.gate = __import__('threading').Event()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.gate.set()
        dl.flush(10)
        self.db.close(); self.eng.dispose()

    def hung(self):
        """The writer blocks on its first insert until the gate opens."""
        return patch.object(dl, '_insert', side_effect=lambda *a: self.gate.wait(20))

    def rows(self):
        s = sessionmaker(bind=self.eng, future=True)()
        try:
            return [(r.kind, r.order_id, r.data) for r in s.query(DecisionLog).order_by(DecisionLog.id).all()]
        finally:
            s.close()

    def test_a_hung_writer_adds_no_time_to_commit(self):
        import time
        with self.hung():
            self.o.qty = 4
            dl.record(self.db, user_id=self.u.id, kind='fill', order=self.o)
            t = time.perf_counter(); self.db.commit(); took = time.perf_counter() - t
            self.assertLess(took, 0.2)
            self.assertFalse(dl.flush(0.2))                   # the log is still stuck - and nobody waited for it
            self.assertEqual(self.db.get(Order, self.o.id).qty, 4)
            self.gate.set()
            self.assertTrue(dl.flush(10))
        dl.record(self.db, user_id=self.u.id, kind='exit', order=self.o); self.db.commit()
        self.assertTrue(dl.flush(10))
        self.assertEqual([(k, oid) for k, oid, _ in self.rows()], [('exit', self.o.id)])

    def test_skip_replies_at_once_and_makes_no_scanner_call_on_the_request(self):
        import threading, time
        calls = []

        def slow(name, out):
            def f(db, u):
                calls.append((name, threading.current_thread().name)); time.sleep(1.0)
                return out
            return f
        radar = {'data_mode': 'live', 'all': [{'symbol': 'NSE:AAA-EQ', 'state': 'RETEST_READY', 'price': 101.5, 'rvol': 2.2}]}
        with patch.object(scanners, 'radar_state', side_effect=slow('radar', radar)), \
                patch.object(scanners, 'smc_state', side_effect=slow('smc', {'opportunities': []})):
            t = time.perf_counter()
            r = asyncio.run(trading.skip_order(self.o.id, user=self.u, db=self.db))
            took = time.perf_counter() - t
            on_request = list(calls)
            self.assertTrue(dl.flush(15))
        self.assertEqual(r['status'], 'cancelled')
        self.assertLess(took, 0.3)                            # the two 1 s scanner reads are not on the reply
        self.assertEqual(on_request and [c for c in on_request if c[1] != 'decision-log'], [])   # ZERO on the request
        self.assertEqual(calls, [('radar', 'decision-log'), ('smc', 'decision-log')])
        ((kind, oid, data),) = self.rows()
        self.assertEqual((kind, oid, data['status'], data['price'], data['context']['orb']['rvol']),
                         ('ticket_skipped', self.o.id, 'cancelled', 101.5, 2.2))
        self.assertGreaterEqual(data['context_delay_ms'], 0)

    @in_session                         # an ORB Confirm after 14:30 is refused by design
    def test_confirm_makes_the_same_scanner_calls_and_takes_the_same_time_with_and_without_the_log(self, _clock):
        import threading, time

        def run(order):
            calls = []

            def radar(db, u):
                me = threading.current_thread().name
                calls.append(me)
                if me == 'decision-log':
                    time.sleep(1.0)                           # slow ONLY for the log's own read
                return {'data_mode': 'live', 'all': [{'symbol': 'NSE:AAA-EQ', 'state': 'RETEST_READY',
                                                      'underlying_state': 'RETEST_READY', 'side': 'LONG', 'price': 100.2}]}
            with patch.object(scanners, 'radar_state', side_effect=radar), \
                    patch.object(scanners, 'smc_state', side_effect=lambda db, u: radar(db, u) and {'opportunities': []}), \
                    patch.object(oe, '_account_gate', return_value=(False, '', False)):
                t = time.perf_counter()
                r = asyncio.run(trading.confirm_order(order.id, user=self.u, db=self.db))
                took = time.perf_counter() - t
                mine = [c for c in calls if c != 'decision-log']
                self.assertTrue(dl.flush(15))
            return r['status'], len(mine), took
        o2 = Order(user_id=self.u.id, symbol='NSE:AAA-EQ', side='LONG', qty=3, entry=100.0, stop=98.0, status='awaiting',
                   mode='paper', source='auto', order_type='market')
        self.db.add(o2); self.db.commit()
        with patch.object(dl, 'before', return_value=None):   # the log switched off
            base = run(o2)
        with_log = run(self.o)
        self.assertEqual(with_log[:2], base[:2])              # same reply, same scanner calls on the request
        self.assertLess(with_log[2], base[2] + 0.3)
        self.assertEqual([k for k, _, _ in self.rows()], ['ticket_confirmed'])
        # a second tap: refused as before, and exactly one more row
        with patch.object(scanners, 'radar_state', return_value={'offline': True}):
            self.assertEqual(asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db)).status_code, 400)
            self.assertTrue(dl.flush(10))
        self.assertEqual([k for k, _, _ in self.rows()], ['ticket_confirmed', 'ticket_refused'])

    def test_a_live_auto_order_reaches_the_broker_without_waiting_on_the_log(self):
        import time
        self.u.trading_mode = 'live'; self.db.commit()
        oe._ENTRY_COOLDOWN.clear()
        seen = {}

        def place(*a, **k):
            seen.update(at=time.perf_counter(), log_pending=dl._W['q'].unfinished_tasks, tag=k.get('order_tag'))
            return 'B1'
        with self.hung(), patch('server.broker_orders.place_live_order', side_effect=place), \
                patch('server.broker_orders.tick_sizes_loaded', return_value=True):
            dl.record(self.db, user_id=self.u.id, kind='fill', order=self.o)       # a non-empty buffer on this pass
            t = time.perf_counter()
            o = oe._place_auto_order(self.db, self.u, symbol='BBB', side='LONG', qty=10, entry=100.0, stop=95.0,
                                     target=None, order_type='market', source='auto', margin_used=0.0, note='t',
                                     sdata={}, cfg={}, app_id='A', token='T', exec_mode='auto')
            done = time.perf_counter()
            self.assertEqual((o.status, o.mode, o.broker_order_id, seen['tag']), ('pending', 'live', 'B1', f'rr{o.id}'))
            self.assertGreaterEqual(seen['log_pending'], 1)   # the log was still stuck when the order was sent
            self.assertLess(seen['at'] - t, 0.2)
            self.assertLess(done - t, 0.3)
            self.gate.set()
            self.assertTrue(dl.flush(10))

    def test_a_full_queue_drops_rows_without_raising(self):
        before = dict(dl._STATS)
        with patch.object(dl, '_QMAX', 2), self.hung(), patch('server.db.engine', self.eng):
            dl._W['q'] = None                                 # a fresh (tiny) queue
            for i in range(8):
                dl.record(None, user_id=self.u.id, kind='fill', symbol=f'S{i}')
            self.assertGreaterEqual(dl._STATS['dropped'] - before['dropped'], 5)
            self.gate.set()
            self.assertTrue(dl.flush(10))
        dl._W['q'] = None                                     # back to a full-size queue for everyone else

    def test_nothing_thrown_in_the_worker_reaches_a_caller_or_stops_the_writer(self):
        with patch.object(dl, '_process', side_effect=Slow('boom')):
            dl.record(self.db, user_id=self.u.id, kind='fill', order=self.o)
            self.db.commit()                                  # must not raise
            self.assertTrue(dl.flush(10))
        self.assertTrue(dl._W['thread'].is_alive())
        dl.record(self.db, user_id=self.u.id, kind='exit', order=self.o); self.db.commit()
        self.assertTrue(dl.flush(10))
        self.assertEqual([k for k, _, _ in self.rows()], ['exit'])

    def test_one_bad_row_does_not_drop_the_others_and_a_dead_thread_is_replaced(self):
        real = dl._insert
        with patch.object(dl, '_insert', side_effect=lambda b, r: (_ for _ in ()).throw(RuntimeError('bad row'))
                          if r['kind'] == 'fill' else real(b, r)):
            for k in ('ticket_shown', 'fill', 'exit'):
                dl.record(self.db, user_id=self.u.id, kind=k, order=self.o)
            self.db.commit()
            self.assertTrue(dl.flush(10))
        self.assertEqual([k for k, _, _ in self.rows()], ['ticket_shown', 'exit'])
        dl._W['thread'] = None                                # as if the thread had died
        dl.record(self.db, user_id=self.u.id, kind='fill', order=self.o); self.db.commit()
        self.assertTrue(dl.flush(10))
        self.assertEqual([k for k, _, _ in self.rows()], ['ticket_shown', 'exit', 'fill'])

    def test_the_worker_gets_plain_values_only(self):
        got = []
        with patch.object(dl, '_process', side_effect=got.append):
            n = Order(user_id=self.u.id, symbol='CCC', side='LONG', qty=1, entry=1.0, mode='paper', source='auto')
            self.db.add(n)
            dl.record(self.db, user_id=self.u.id, kind='ticket_shown', order=n, data={'signal': {'a': 1}})
            self.db.commit()
            self.assertTrue(dl.flush(10))
        (job,) = got
        (rec,) = job['recs']
        self.assertEqual(set(rec), {'at', 'day', 'user_id', 'order_id', 'symbol', 'strategy', 'kind', 'mode', 'sim', 'data'})
        self.assertEqual((rec['order_id'], rec['symbol']), (n.id, 'CCC'))
        self.assertTrue(all(isinstance(v, (int, str, dict, datetime, type(None))) for v in rec.values()))
        self.assertIs(job['bind'], self.eng); self.assertIsNone(job['ctx'])



def L(i, at, kind, oid, **data):
    return {'id': i, 'at': f'2026-12-16T{at}', 'day': '2026-12-16', 'user_id': 1, 'order_id': oid, 'symbol': 'AAA',
            'strategy': data.pop('strategy', 'orb'), 'kind': kind, 'mode': 'live', 'sim': 0, 'data': data}


class JoinDayTest(unittest.TestCase):
    def test_a_confirmed_ticket_from_shown_to_exit_with_the_delays(self):
        rows = [
            L(6, '04:20:00', 'exit', 7, price=104.0, qty=4, reason='stop', pnl=16.0, result_r=1.0),
            L(1, '04:05:00', 'ticket_shown', 7, side='LONG', qty=5, entry=100.0, stop=98.0, exec_mode='semi',
              status='awaiting', risk_inr=10.0, signal={'state': 'RETEST_READY', 'rvol': 2.0}),
            L(2, '04:05:20', 'ticket_edit', 7, field='qty', old=5, new=4, price=100.2),
            L(3, '04:05:30', 'ticket_refused', 7, message='Not placed: the signal could not be checked yet'),
            L(4, '04:05:42', 'ticket_confirmed', 7, qty=4, entry=100.0, stop=98.0, price=100.3,
              context={'orb': {'state': 'RETEST_READY'}, 'last_price': 100.3}),
            L(5, '04:05:45', 'fill', 7, price=100.3, qty=4, side='LONG'),
            L(7, '04:10:00', 'order_edit', 7, field='stop', old=98.0, new=100.0, price=102.0),
            L(8, '04:19:58', 'order_close', 7, ok=True, context={'last_price': 104.0}),
            L(9, '04:00:00', 'ticket_shown', None),
        ]
        out = dl.join_day(rows)
        (t,), (p,) = out['tickets'], out['positions']
        self.assertEqual(out['unattached'], 1)
        self.assertEqual((t['order_id'], t['decision'], t['decide_secs'], t['fill_secs'], t['hold_secs']),
                         (7, 'confirmed', 42.0, 3.0, 855.0))
        self.assertEqual((t['shown']['qty'], t['decided']['qty'], t['decided']['price'], t['signal']['rvol']), (5, 4, 100.3, 2.0))
        self.assertEqual([(e['field'], e['old'], e['new']) for e in t['edits']], [('qty', 5, 4)])
        self.assertEqual(len(t['refusals']), 1)
        self.assertEqual((t['exit_reason'], t['pnl'], t['context']['last_price']), ('stop', 16.0, 100.3))
        self.assertEqual((p['opened_via'], p['entry_price'], p['qty'], p['exit_price'], p['pnl'], p['result_r']),
                         ('ticket', 100.3, 4, 104.0, 16.0, 1.0))
        self.assertEqual(([(e['field'], e['new']) for e in p['edits']], p['close_secs'], p['hold_secs']),
                         ([('stop', 100.0)], 2.0, 855.0))

    def test_skipped_withdrawn_auto_and_undecided_tickets(self):
        out = dl.join_day([
            L(1, '04:05:00', 'ticket_shown', 1, exec_mode='semi', status='awaiting'),
            L(2, '04:05:09', 'ticket_skipped', 1, secs_since_shown=9.0),
            L(3, '04:06:00', 'ticket_shown', 2, exec_mode='semi', status='awaiting'),
            L(4, '04:06:17', 'ticket_withdrawn', 2, reason='signal withdrawn before confirmation: now RISK_FAIL'),
            L(5, '04:07:00', 'ticket_shown', 3, exec_mode='auto', status='pending'),
            L(6, '04:07:02', 'fill', 3, price=50.0, qty=1),
            L(7, '04:08:00', 'ticket_shown', 4, exec_mode='semi', status='awaiting'),
            L(8, '04:09:00', 'ticket_skipped', 5, secs_since_shown=31.5),          # its "shown" is on another page / day
        ])
        t = {x['order_id']: x for x in out['tickets']}
        self.assertEqual([(t[i]['decision'], t[i]['decide_secs']) for i in (1, 2, 3, 4, 5)],
                         [('skipped', 9.0), ('withdrawn', 17.0), ('auto', None), ('undecided', None), ('skipped', 31.5)])
        self.assertIn('RISK_FAIL', t[2]['reason'])
        self.assertEqual((t[3]['fill_secs'], t[3]['exit_at'], t[4]['fill_at']), (2.0, None, None))
        self.assertEqual([p['order_id'] for p in out['positions']], [3])

    def test_manual_and_fyers_positions(self):
        out = dl.join_day([
            L(1, '05:00:00', 'manual_order', 8, strategy='manual', qty=10, context={'last_price': 20.0}),
            L(2, '05:00:01', 'fill', 8, strategy='manual', price=20.0, qty=10, side='SHORT'),
            L(3, '05:30:00', 'fyers_adopt', 9, strategy='fyers', side='LONG', qty=20, avg_price=100.0,
              context={'last_price': 100.5}),
            L(4, '05:40:00', 'fyers_merge', 9, strategy='fyers', added=5, avg_price=100.4, at_close=False),
            L(5, '06:00:00', 'exit', 9, strategy='fyers', price=103.0, qty=25, reason='square_off', pnl=65.0),
        ])
        self.assertEqual(out['tickets'], [])
        m, f = out['positions']
        self.assertEqual((m['opened_via'], m['side'], m['entry_price'], m['context_at_open']['last_price'], m['exit_at']),
                         ('manual', 'SHORT', 20.0, 20.0, None))
        self.assertEqual((f['opened_via'], f['entry_price'], f['qty'], f['merges'][0]['added'], f['exit_qty'], f['pnl'],
                          f['hold_secs']), ('fyers', 100.0, 20, 5, 25, 65.0, 1800.0))
        self.assertEqual(dl.join_day([]), {'tickets': [], 'positions': [], 'unattached': 0})


if __name__ == '__main__':
    unittest.main()
