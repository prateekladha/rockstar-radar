"""Audit 2026-12-18 (FEED + FIGURES): the figures shown to the owner. Ported from the auditor's probes
(audit/feed/part2/probe1.py, probe2.py, p1_probes.py P9, p1b.py, p2_sched_journal.py J1-J3).

Owner's rule: in LIVE every P&L figure is FYERS's; the platform's rows are only "of which"; nothing is called net /
after costs unless charges are really deducted."""
import asyncio
import csv
import io
import json
import unittest
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST, now_ist
from server import charges, fyers_pnl, notifications, order_engine as oe
from server.models import AutoVerdict, Base, Order, SignalLog, User
from server.routers import insights, trading

NOW = datetime(2026, 12, 17, 15, 50, tzinfo=IST)
T0 = datetime(2026, 12, 17, 5, 0)                       # 10:30 IST, naive UTC as the tables store it


def mkdb():
    e = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
    Base.metadata.create_all(e)
    return sessionmaker(bind=e, autoflush=False, future=True)()


def user(db, mode='live', **kw):
    u = User(email=f'{mode}{db.query(User).count()}@x', name=kw.pop('name', 'U'), trading_mode=mode, household_id=1, **kw)
    db.add(u); db.commit()
    return u


def ctx(now=NOW, capital=True):
    s = ExitStack()
    ps = [patch('radar.utils.now_ist', return_value=now), patch.object(insights, 'now_ist', return_value=now),
          patch.object(insights, 'seed_demo_orders'), patch('server.order_engine._price_map', return_value={}),
          patch('server.fyers_pnl.refresh_async', return_value=False), patch.object(fyers_pnl, 'PAGE_READS', False)]
    if capital:
        ps.append(patch.object(trading, '_capital_today', return_value=None))
    for p in ps:
        s.enter_context(p)
    return s


def live_close(db, u, sym, entry, exit_, qty=100, stop=None, side='LONG', closed=T0, **kw):
    o = Order(user_id=u.id, symbol=f'NSE:{sym}-EQ', side=side, qty=qty, entry=entry, fill_price=entry, stop=stop,
              init_stop=stop, status='open', mode=kw.pop('mode', 'live'), sim=kw.pop('sim', 0), source=kw.pop('source', 'auto'),
              created_at=closed, **kw)
    db.add(o); db.commit()
    with patch('radar.utils.now_ist', return_value=NOW):
        oe.mark_closed(o, exit_, reason='target')
    o.closed_at = closed
    db.commit()
    return o


class LiveRowsNetIsEstimatedNotGross(unittest.TestCase):
    """F-A1 / F-A2 / F-A3."""

    def setUp(self):
        self.db = mkdb()
        self.u = user(self.db)
        # +30 gross on 1.3 lakh a side: the charges are larger than that
        self.o = live_close(self.db, self.u, 'RELIANCE', 1300.0, 1300.30, stop=1290.0)
        self.est = charges.row_charges(self.o, self.o.exit_price, charges.rates_from_config({}))['total']

    def test_the_premise_a_live_close_books_gross_and_no_charges(self):
        self.assertEqual((self.o.gross_pnl, self.o.charges, self.o.pnl), (30.0, 0.0, 30.0))
        self.assertGreater(self.est, 30.0)

    def test_order_history_row_carries_estimated_charges_and_net(self):
        p = self.o.public()
        self.assertAlmostEqual(p['charges_est'], self.est, places=2)
        self.assertAlmostEqual(p['net_est'], 30.0 - self.est, places=2)
        self.assertLess(p['net_est'], 0)
        self.assertEqual(p['pnl'], 30.0)                        # the stored figure is untouched (gross)

    def test_paper_and_open_rows_carry_no_estimate(self):
        u = user(self.db, 'paper')
        o = live_close(self.db, u, 'ITC', 400.0, 404.0, stop=398.0, mode='paper')
        p = o.public()
        self.assertIsNone(p['charges_est']); self.assertIsNone(p['net_est'])
        self.assertGreater(p['charges'], 0)                     # paper: modelled charges really deducted
        op = Order(user_id=self.u.id, symbol='NSE:X-EQ', side='LONG', qty=1, entry=1.0, status='open', mode='live')
        self.assertIsNone(op.public()['net_est'])

    def test_a_gross_win_that_loses_after_charges_is_not_a_win(self):
        with ctx():
            p = trading.compute_pnl(self.db, self.u, 'live')
            ins = insights.insights(user=self.u, db=self.db, mode='live')
        self.assertEqual((p['wins'], p['win_rate']), (0, 0))
        self.assertEqual((p['win_scope'], p['win_basis']), ('all_time', 'est_charges'))
        self.assertEqual((ins['wins'], ins['losses'], ins['win_rate']), (0, 1, 0))
        self.assertEqual(ins['long']['win_rate'], 0)

    def test_a_real_win_still_counts(self):
        live_close(self.db, self.u, 'SBIN', 800.0, 810.0, stop=795.0)           # +1000 gross
        with ctx():
            p = trading.compute_pnl(self.db, self.u, 'live')
        self.assertEqual((p['wins'], p['trades'], p['win_rate']), (1, 2, 50.0))

    def test_strategy_review_live_costs_are_estimated_and_net_is_gross_less_them(self):
        with ctx():
            rev = insights.strategy_review(user=self.u, db=self.db, mode='live')
        c = rev['costs']
        self.assertEqual(c['gross_pnl'], 30.0)
        self.assertAlmostEqual(c['charges'], self.est, places=2)
        self.assertAlmostEqual(c['net_pnl'], 30.0 - self.est, places=2)
        self.assertTrue(c['charges_estimated'])

    def test_strategy_review_paper_is_unchanged_and_not_flagged(self):
        u = user(self.db, 'paper')
        o = live_close(self.db, u, 'ITC', 400.0, 404.0, stop=398.0, mode='paper')
        with ctx():
            c = insights.strategy_review(user=u, db=self.db, mode='paper')['costs']
        self.assertEqual((c['gross_pnl'], c['charges'], c['net_pnl']), (o.gross_pnl, o.charges, o.pnl))
        self.assertFalse(c['charges_estimated'])


class RStatisticsTest(unittest.TestCase):
    """F-A5: a row without a stop has no R. It is not a 0R trade."""

    def setUp(self):
        self.db = mkdb()
        self.u = user(self.db, 'paper')
        self.a = live_close(self.db, self.u, 'A', 100.0, 90.0, qty=10, stop=None, mode='paper', source='manual')
        self.b = live_close(self.db, self.u, 'B', 100.0, 101.0, qty=10, stop=101.0, side='SHORT', mode='paper', source='manual')
        with ctx():
            self.ins = insights.insights(user=self.u, db=self.db, mode='paper')

    def test_premise(self):
        self.assertIsNone(self.a.result_r)
        self.assertEqual(self.b.result_r, -1.0)

    def test_rows_without_a_stop_are_left_out_and_counted(self):
        i = self.ins
        self.assertEqual((i['trades'], i['r_trades'], i['no_stop_trades']), (2, 1, 1))
        self.assertEqual(i['total_r'], -1.0)
        self.assertEqual(i['expectancy_r'], -1.0)               # was -0.5: the no-stop loser counted as a 0R trade
        self.assertEqual(i['avg_r'], -1.0)
        self.assertEqual(i['r_basis'], 'gross')

    def test_best_and_worst_never_carry_a_null_r(self):
        i = self.ins
        self.assertEqual(i['best'], {'symbol': 'NSE:B-EQ', 'r': -1.0})          # was A with r None -> "+nullR"
        self.assertEqual(i['worst'], {'symbol': 'NSE:B-EQ', 'r': -1.0})
        self.assertEqual([e['symbol'] for e in i['equity']], ['NSE:B-EQ'])

    def test_no_rated_trade_at_all(self):
        db = mkdb(); u = user(db, 'paper')
        live_close(db, u, 'A', 100.0, 90.0, qty=10, stop=None, mode='paper', source='manual')
        with ctx():
            i = insights.insights(user=u, db=db, mode='paper')
        self.assertEqual((i['best'], i['worst'], i['expectancy_r'], i['total_r'], i['no_stop_trades']), (None, None, 0, 0, 1))


class CapitalBarTest(unittest.TestCase):
    """F-A6: "N of M positions" is the engine's own count; used / free is margin on app-placed real rows."""

    SNAP = {'total': 600000.0, 'intraday': 600000.0, 'swing_share_pct': 0, 'swing_target': 0, 'swing_value': 0,
            'swing_reserved': 0}

    def bar(self, db, u, mode='live', manual=None):
        with patch('radar.utils.now_ist', return_value=NOW), patch('server.capital.snapshot', return_value=self.SNAP), \
                patch('radar.control.user_settings', return_value={'max_concurrent_positions': 3}), \
                patch.object(oe, '_manual_positions', return_value=manual or {}):
            return (trading._capital_today(db, u, mode),
                    oe._slots_left(db, u, {'max_concurrent_positions': 3}, {}))

    def test_positions_is_what_the_engine_counts(self):
        db = mkdb(); u = user(db)
        for sym, src, st in (('A', 'auto', 'open'), ('B', 'auto', 'awaiting'), ('C', 'fyers', 'open'), ('D', 'manual', 'open')):
            db.add(Order(user_id=u.id, symbol=f'NSE:{sym}-EQ', side='LONG', qty=1, entry=100.0, fill_price=100.0, status=st,
                         mode='live', sim=0, source=src, margin_used=(20000.0 if src != 'fyers' else None)))
        db.commit()
        bar, left = self.bar(db, u)
        self.assertEqual(left, 0)                                # the engine: full (auto open + awaiting + adopted)
        self.assertEqual((bar['positions'], bar['max_positions'], bar['positions_full']), (3, 3, True))   # was 1 of 3
        self.assertFalse(bar['positions_excl_manual'])
        bar, left = self.bar(db, u, manual={'ZZZ': 10})          # a hand-placed FYERS position counts for the engine
        self.assertEqual(bar['positions'], 3 - left)

    def test_used_is_the_engines_margin_sum_for_this_mode(self):
        db = mkdb(); u = user(db, 'paper')
        mk = lambda sym, mode, m: db.add(Order(user_id=u.id, symbol=f'NSE:{sym}-EQ', side='LONG', qty=1, entry=100.0,
                                               status='open', mode=mode, sim=0, source='manual', margin_used=m))
        mk('A', 'paper', 20000.0); mk('B', 'live', 50000.0)      # B is the other mode; A a hand order from the form
        db.commit()
        bar, _ = self.bar(db, u, 'paper')
        self.assertEqual(bar['used'], round(oe.committed_margin(db, u, 'paper')))
        self.assertEqual((bar['used'], bar['free'], bar['used_scope']), (20000, 580000, 'app_orders'))

    def test_a_cold_live_cache_never_starts_a_broker_read_and_says_what_is_missing(self):
        db = mkdb(); u = user(db)
        db.add(Order(user_id=u.id, symbol='NSE:A-EQ', side='LONG', qty=1, entry=100.0, status='open', mode='live', sim=0,
                     source='auto', margin_used=1.0))
        db.commit()
        with patch.object(oe, '_live_creds', return_value=('APP', 'tok')), \
                patch('server.broker_orders._pnl_cache_get', return_value=None), \
                patch('server.broker_orders.broker_pnl_snapshot', side_effect=AssertionError('page read FYERS')):
            bar, _ = self.bar(db, u)
        self.assertEqual((bar['positions'], bar['positions_excl_manual']), (1, True))


class CapitalBarNeverReadsFyersTest(unittest.TestCase):
    """Reviewer r2 D: a web request must never start a FYERS positions read, even if the cache expires between a
    warm check and the count. The count uses the cached snapshot read ONCE."""

    def test_cache_expiring_mid_request_still_makes_no_broker_read(self):
        import time as _t
        from server import broker_orders as bo
        db = mkdb(); u = user(db)
        db.add(Order(user_id=u.id, symbol='NSE:A-EQ', side='LONG', qty=1, entry=100.0, status='open', mode='live', sim=0,
                     source='auto', margin_used=1.0))
        db.commit()
        calls = {'n': 0}

        def cache_get(app_id, ttl):
            calls['n'] += 1
            return {'ts': _t.time() - 600, 'eq_net': {'ZZZ': 5}} if calls['n'] == 1 else None   # expires after 1st look
        with patch('radar.utils.now_ist', return_value=NOW), patch('server.capital.snapshot', return_value=CapitalBarTest.SNAP), \
                patch('radar.control.user_settings', return_value={'max_concurrent_positions': 3}), \
                patch.object(oe, '_live_creds', return_value=('APP', 'tok')), \
                patch.object(bo, '_pnl_cache_get', side_effect=cache_get), \
                patch.object(bo, '_read_positions', side_effect=AssertionError('the page read FYERS positions')) as rp, \
                patch.object(bo, 'broker_pnl_snapshot', side_effect=AssertionError('the page asked for a FYERS read')) as bs:
            bar = trading._capital_today(db, u, 'live')
        self.assertIsNotNone(bar)
        self.assertEqual((rp.call_count, bs.call_count), (0, 0))       # (the engine's helpers swallow errors: count calls)
        self.assertEqual((bar['positions'], bar['positions_excl_manual']), (2, False))   # 1 auto + 1 hand-placed (ZZZ)


class OwnerDailySummaryTest(unittest.TestCase):
    """F-A7: FYERS rupees and paper rupees are different money."""

    def send(self, db, fy):
        with mock.patch.dict('os.environ', {'SUPPORT_TELEGRAM_BOT_TOKEN': 'x', 'SUPPORT_TELEGRAM_CHAT_ID': 'c'}), \
                mock.patch('server.crypto.decrypt', return_value='tok'), \
                mock.patch.object(notifications, '_fyers_today', side_effect=lambda d, usr: fy.get(usr.id)), \
                mock.patch.object(notifications, 'send_telegram', return_value={'ok': True}) as send:
            ok = notifications.notify_daily_pnl(db)
        return ok, send.call_args[0][0]

    def setUp(self):
        self.db = db = mkdb()
        db.add(User(id=1, household_id=1, email='live@x', name='LiveUser', trading_mode='live'))
        db.add(User(id=2, household_id=1, email='paper@x', name='PaperUser', trading_mode='paper'))
        db.add(Order(user_id=2, status='closed', mode='paper', sim=0, closed_at=datetime.now(timezone.utc), pnl=50000.0))
        db.commit()
        self.fy = {1: {'gross': -1200.0, 'realized': -1200.0, 'unrealized': 0.0, 'stocks': 2, 'open': 0}}

    def test_live_and_paper_have_their_own_totals(self):
        ok, text = self.send(self.db, self.fy)
        self.assertTrue(ok)
        self.assertIn('Live total (FYERS, before charges): ₹-1,200', text)
        self.assertIn('Paper total: ₹50,000', text)
        self.assertNotIn('48,800', text)                         # the old "Total": -1,200 + 50,000
        self.assertNotIn('<b>Total:', text)
        self.assertLess(text.index('Live (FYERS)'), text.index('LiveUser'))
        self.assertLess(text.index('<b>Paper</b>'), text.index('PaperUser'))

    def test_a_live_user_with_only_hand_trades_appears(self):
        _, text = self.send(self.db, self.fy)                    # no platform row at all for user 1
        self.assertIn('LiveUser: ₹-1,200 (FYERS, before charges; of which platform trades ₹0, 0)', text)

    def test_the_fallback_line_is_marked_and_kept_out_of_the_fyers_total(self):
        self.db.add(Order(user_id=1, status='closed', mode='live', sim=0, closed_at=datetime.now(timezone.utc), pnl=700.0))
        self.db.commit()
        _, text = self.send(self.db, {})                         # FYERS could not be read
        self.assertIn('LiveUser: ₹700 (platform rows only — FYERS not read; 1 trade)', text)
        self.assertNotIn('Live total', text)                    # nobody was read from FYERS: no FYERS total at all
        self.assertIn('1 live user not read from FYERS — not in this total', text)

    def test_a_live_user_not_read_and_without_platform_trades_is_counted_not_listed(self):
        _, text = self.send(self.db, {})
        self.assertNotIn('LiveUser', text)
        self.assertIn('1 live user not read from FYERS — not in this total', text)

    def test_a_live_user_fyers_read_flat_is_not_called_unread(self):
        # Reviewer r2 F: a successful read with no positions is FYERS saying "flat", not a failed read.
        snap = {'eq_per_symbol': {}, 'eq_realized': 0, 'eq_unrealized': 0}
        with mock.patch('server.scanners._own_broker', return_value=mock.Mock(app_id='X', token_enc='e')), \
                mock.patch('server.scanners._token_is_fresh_today', return_value=True), \
                mock.patch('server.crypto.decrypt', return_value='tok'), \
                mock.patch('server.broker_orders.broker_pnl_snapshot', return_value=snap), \
                mock.patch('server.fyers_pnl.today_row', return_value=None):
            fy = notifications._fyers_today(self.db, self.db.get(User, 1))
            self.assertEqual((fy['gross'], fy['stocks'], fy.get('flat')), (0.0, 0, True))
        _, text = self.send(self.db, {1: fy})
        self.assertNotIn('not read', text)
        self.assertNotIn('LiveUser', text)                       # idle: FYERS flat and no platform trade
        self.db.add(Order(user_id=1, status='closed', mode='live', sim=0, closed_at=datetime.now(timezone.utc), pnl=-40.0))
        self.db.commit()
        _, text = self.send(self.db, {1: fy})
        self.assertIn('LiveUser: ₹0 (FYERS, before charges; of which platform trades ₹-40, 1)', text)

    def test_a_failed_read_is_none(self):
        with mock.patch('server.scanners._own_broker', return_value=mock.Mock(app_id='X', token_enc='e')), \
                mock.patch('server.scanners._token_is_fresh_today', return_value=True), \
                mock.patch('server.crypto.decrypt', return_value='tok'), \
                mock.patch('server.broker_orders.broker_pnl_snapshot', side_effect=RuntimeError('down')), \
                mock.patch('server.fyers_pnl.today_row', return_value=None):
            self.assertIsNone(notifications._fyers_today(self.db, self.db.get(User, 1)))

    def test_an_undelivered_summary_is_reported_as_a_failure(self):
        with mock.patch.dict('os.environ', {'SUPPORT_TELEGRAM_BOT_TOKEN': 'x', 'SUPPORT_TELEGRAM_CHAT_ID': 'c'}), \
                mock.patch('server.crypto.decrypt', return_value='tok'), \
                mock.patch.object(notifications, '_fyers_today', return_value=None), \
                mock.patch.object(notifications, 'send_telegram', return_value={'ok': False, 'message': 'unreachable'}):
            self.assertIs(notifications.notify_daily_pnl(self.db), False)
        with mock.patch.dict('os.environ', {'SUPPORT_TELEGRAM_BOT_TOKEN': '', 'SUPPORT_TELEGRAM_CHAT_ID': ''}):
            self.assertIsNone(notifications.notify_daily_pnl(self.db))      # no bot set: not a failure to retry


class JournalChipAndExportTest(unittest.TestCase):
    """F-A8 / F-A10."""

    def setUp(self):
        self.db = db = mkdb()
        self.u = u = user(db)
        for sym, side in (('TCS', 'LONG'), ('INFY', 'SHORT'), ('SBIN', 'LONG'), ('ITC', 'LONG'), ('LT', 'LONG')):
            db.add(SignalLog(user_id=u.id, day='2026-12-17', symbol=f'NSE:{sym}-EQ', side=side, state='CONFIRMED', score=80, ts=T0))
        o = lambda sym, side, status, mode='live', sim=0, **kw: db.add(Order(
            user_id=u.id, symbol=f'NSE:{sym}-EQ', side=side, qty=1, entry=1.0, status=status, mode=mode, sim=sim, created_at=T0, **kw))
        o('TCS', 'LONG', 'cancelled', exit_reason='skipped')                 # a ticket the owner skipped
        o('INFY', 'LONG', 'closed', mode='paper', sim=1, pnl=5.0)            # only a practice order, other side
        o('SBIN', 'LONG', 'closed', closed_at=T0, gross_pnl=100.0, pnl=100.0, exit_price=2.0, fill_price=1.0)   # really traded, live
        o('ITC', 'SHORT', 'open')                                            # traded, but the other side
        o('LT', 'LONG', 'closed', mode='paper', pnl=1.0)                     # a paper trade
        db.commit()

    def chips(self, **kw):
        out = insights.journal(user=self.u, db=self.db, day='2026-12-17', q='', side='', view='all', sort='time',
                               page=1, page_size=50, **kw)
        return {r['symbol'].split(':')[1][:-3]: r['acted'] for r in out['items']}, out

    def test_traded_means_filled_in_this_book_on_this_side(self):
        got, out = self.chips(mode='live')
        self.assertEqual(got, {'TCS': False, 'INFY': False, 'SBIN': True, 'ITC': False, 'LT': False})
        self.assertEqual(out['book'], 'live')

    def test_the_paper_view_shows_paper_trades(self):
        got, out = self.chips(mode='paper')
        self.assertEqual(got, {'TCS': False, 'INFY': False, 'SBIN': False, 'ITC': False, 'LT': True})
        self.assertEqual(out['book'], 'paper')

    def test_without_a_view_the_accounts_own_book_is_used(self):
        got, out = self.chips()
        self.assertEqual((got['SBIN'], got['LT'], out['book']), (True, False, 'live'))

    def test_practice_shows_practice_orders_only(self):
        self.u.sim_enabled = 1
        self.db.add(Order(user_id=self.u.id, symbol='NSE:TCS-EQ', side='LONG', qty=1, entry=1.0, status='open', mode='paper',
                          sim=1, created_at=T0))
        self.db.commit()
        got, out = self.chips(mode='live')
        self.assertEqual((got['TCS'], got['SBIN'], out['book']), (True, False, 'sim'))

    def export(self, **kw):
        with patch.object(insights, 'seed_demo_orders'):
            resp = insights.audit_csv(user=self.u, db=self.db, **kw)

        async def body(r):
            return ''.join([c if isinstance(c, str) else c.decode() async for c in r.body_iterator])
        return list(csv.DictReader(io.StringIO(asyncio.run(body(resp)))))

    def test_export_respects_the_view_and_names_the_book(self):
        live = self.export(mode='live')
        self.assertEqual({r['book'] for r in live}, {'live'})
        self.assertEqual(sorted(r['symbol'] for r in live), ['NSE:ITC-EQ', 'NSE:SBIN-EQ', 'NSE:TCS-EQ'])
        paper = self.export(mode='paper')
        self.assertEqual([(r['symbol'], r['book']) for r in paper], [('NSE:LT-EQ', 'paper')])   # no practice row
        both = self.export()
        self.assertEqual({r['book'] for r in both}, {'live', 'paper'})                         # real rows, tagged

    def test_export_in_practice_is_practice_only(self):
        self.u.sim_enabled = 1
        rows = self.export(mode='live')
        self.assertEqual([(r['symbol'], r['book']) for r in rows], [('NSE:INFY-EQ', 'sim')])

    def test_export_live_net_is_gross_less_estimated_charges_and_says_so(self):
        live_close(self.db, self.u, 'RELIANCE', 1300.0, 1301.0, stop=1290.0)          # +100 gross on 1.3 lakh a side
        row = next(r for r in self.export(mode='live') if r['symbol'] == 'NSE:RELIANCE-EQ')
        self.assertEqual(row['charges_basis'], 'estimated')
        self.assertAlmostEqual(float(row['pnl_net']), 100.0 - float(row['charges']), places=2)
        self.assertGreater(float(row['charges']), 0)
        self.assertEqual(next(r for r in self.export(mode='paper'))['charges_basis'], 'modelled')

    def test_existing_columns_keep_their_place_and_new_ones_come_last(self):
        with patch.object(insights, 'seed_demo_orders'):
            resp = insights.audit_csv(user=self.u, db=self.db, mode='live')

        async def body(r):
            return ''.join([c if isinstance(c, str) else c.decode() async for c in r.body_iterator])
        header = next(csv.reader(io.StringIO(asyncio.run(body(resp)))))
        self.assertEqual(header, ['placed', 'closed', 'symbol', 'side', 'qty', 'entry', 'stop', 'target', 'exit', 'status',
                                  'mode', 'source', 'exit_reason', 'gross_pnl', 'charges', 'pnl_net', 'result_r',
                                  'margin_used', 'book', 'charges_basis'])

    def test_a_live_row_without_an_exit_price_has_no_charge_figure(self):
        self.db.add(Order(user_id=self.u.id, symbol='NSE:NOEXIT-EQ', side='LONG', qty=10, entry=100.0, fill_price=100.0,
                          status='closed', mode='live', sim=0, source='fyers', exit_price=None, pnl=50.0, gross_pnl=50.0,
                          created_at=T0, closed_at=T0))
        self.db.commit()
        row = next(r for r in self.export(mode='live') if r['symbol'] == 'NSE:NOEXIT-EQ')
        self.assertEqual((row['charges'], row['pnl_net'], row['charges_basis']), ('', '', 'unavailable'))


class JournalRowsTest(unittest.TestCase):
    """F-A9."""

    def setUp(self):
        from server import journaling
        self.J = journaling
        self.db = mkdb()
        self.row = lambda **k: {'symbol': 'NSE:SBIN-EQ', 'side': 'LONG', 'score': 60, 'reason': 'r', **k}

    def one(self):
        r = self.db.query(SignalLog).one()
        self.db.refresh(r)
        return r

    def test_the_official_candle_clears_provisional_and_refreshes_the_levels(self):
        J, row = self.J, self.row
        J.record_opportunities(self.db, 1, {'all': [row(state='RETEST_READY', entry=512.3, stop=509.0, target=520.0, provisional=True)]})
        self.assertEqual(self.one().provisional, 1)
        J.record_opportunities(self.db, 1, {'all': [row(state='RETEST_READY', entry=512.9, stop=509.4, target=521.0, provisional=False)]})
        r = self.one()
        self.assertEqual((r.provisional, r.entry, r.stop, r.target), (0, '512.9', '509.4', '521.0'))
        self.assertIn('Official candle confirmed', r.timeline[-1]['detail'])
        n = len(r.timeline)
        J.record_opportunities(self.db, 1, {'all': [row(state='RETEST_READY', entry=513.5, stop=509.4, target=521.0, provisional=False)]})
        self.assertEqual((len(self.one().timeline), self.one().entry), (n, '512.9'))      # an official row is not rewritten

    def test_a_withdrawn_retest_is_marked(self):
        J, row = self.J, self.row
        J.record_opportunities(self.db, 1, {'all': [row(state='RETEST_READY', entry=512.3, stop=509.0, target=520.0, provisional=True)]})
        J.record_opportunities(self.db, 1, {'all': [row(state='CONFIRMED', retest_withdrawn=True, reason='retest not confirmed')]})
        r = self.one()
        self.assertEqual((r.state, r.outcome, r.timeline[-1]['event']), ('RETEST_READY', 'withdrawn', 'RETEST_WITHDRAWN'))
        n = len(r.timeline)
        J.record_opportunities(self.db, 1, {'all': [row(state='CONFIRMED', retest_withdrawn=True)]})
        self.assertEqual(len(self.one().timeline), n)                                    # marked once
        # a REAL retest later: the row is live again, on the official levels
        J.record_opportunities(self.db, 1, {'all': [row(state='RETEST_READY', entry=514.0, stop=510.0, target=523.0,
                                                        provisional=False, retest_withdrawn=True)]})
        r = self.one()
        self.assertEqual((r.outcome, r.entry, r.provisional), ('open', '514.0', 0))

    def test_a_retracted_signal_is_marked(self):
        J, row = self.J, self.row
        J.record_opportunities(self.db, 1, {'all': [row(state='CONFIRMED', entry=512.3, stop=509.0, target=520.0, provisional=True)]})
        J.record_opportunities(self.db, 1, {'all': [row(state='RETRACTED', reason='official candle closed inside')]})
        r = self.one()
        self.assertEqual((r.state, r.outcome, r.timeline[-1]['event']), ('CONFIRMED', 'retracted', 'RETRACTED'))

    def test_a_withdrawn_flag_on_a_row_that_never_journalled_a_retest_changes_nothing(self):
        J, row = self.J, self.row
        J.record_opportunities(self.db, 1, {'all': [row(state='CONFIRMED', entry=512.3, stop=509.0, target=520.0)]})
        J.record_opportunities(self.db, 1, {'all': [row(state='CONFIRMED', retest_withdrawn=True)]})
        self.assertEqual(self.one().outcome, 'open')

    def test_a_retraction_is_recorded_even_when_the_prerequisite_filter_drops_the_row(self):
        # Reviewer item 6: a RETRACTED feed row (rvol often collapses with it) may fail the user's prerequisites;
        # the retraction must still reach the journal, and a filtered-out row must never START a journal row.
        J = self.J
        u = user(self.db)
        J.record_opportunities(self.db, u.id, {'all': [self.row(state='CONFIRMED', entry=512.3, stop=509.0, target=520.0, provisional=True)]})
        feed = {'all': [self.row(state='RETRACTED', reason='official candle closed inside'),
                        self.row(symbol='NSE:ITC-EQ', state='CONFIRMED', retest_withdrawn=True)]}
        with patch('server.scanners.effective_feed', return_value=(object(), feed)), \
                patch('server.scanners.smc_state', return_value={}), \
                patch.object(J, 'apply_prerequisite_filters', return_value=([], 2)):          # everything filtered out
            J.sweep(self.db)
        rows = self.db.query(SignalLog).all()
        self.assertEqual([(r.symbol, r.outcome) for r in rows], [('NSE:SBIN-EQ', 'retracted')])

    def test_practice_signals_do_not_overwrite_the_real_rows(self):
        """SignalLog has no practice/real column: the sweep does not journal a user who is in practice."""
        J = self.J
        self.assertEqual([c.name for c in SignalLog.__table__.columns if 'sim' in c.name], [])
        u = user(self.db)
        J.record_opportunities(self.db, u.id, {'all': [self.row(state='READY', entry=None)]})          # the real feed, 10:00
        u.sim_enabled = 1; self.db.commit()
        practice = {'all': [self.row(state='RETEST_READY', entry=512.3, stop=509.0, target=520.0, provisional=True, qty=1500)]}
        with patch('server.scanners.effective_feed', return_value=(object(), practice)), \
                patch('server.scanners.smc_state', return_value={}), patch.object(J, 'now_ist', return_value=NOW):
            self.assertEqual(J.sweep(self.db), 0)
        r = self.one()
        self.assertEqual((r.state, r.entry), ('READY', None))                                          # untouched
        u.sim_enabled = 0; self.db.commit()
        with patch('server.scanners.effective_feed', return_value=(object(), practice)), \
                patch('server.scanners.smc_state', return_value={}):
            self.assertEqual(J.sweep(self.db), 1)                                                      # real feed: journalled
        self.assertEqual(self.one().state, 'RETEST_READY')


class RadarBookScopeTest(unittest.TestCase):
    """F-B9 / F-B10."""

    def setUp(self):
        from server import scanners
        self.sc = scanners
        self.db = mkdb()
        self.u = user(self.db)
        self.now = datetime(2026, 12, 17, 11, 0, tzinfo=IST)

    def order(self, sym, sim=0, created=T0, status='open', **kw):
        self.db.add(Order(user_id=self.u.id, symbol=f'NSE:{sym}-EQ', side='LONG', qty=1, entry=100.0, status=status,
                          mode='paper' if sim else 'live', sim=sim, source='auto', created_at=created, **kw))
        self.db.commit()

    def enrich(self, *syms):
        state = {'all': [{'symbol': f'NSE:{s}-EQ', 'state': 'RETEST_READY', 'entry_status': 'aged'} for s in syms]}
        with patch.object(self.sc, 'now_ist', return_value=self.now):
            return {r['symbol'].split(':')[1][:-3]: r['entry_status']
                    for r in self.sc._enrich_with_position_context(self.db, self.u, state)['all']}

    def test_in_position_is_this_book_and_today(self):
        self.order('REAL'); self.order('PRAC', sim=1); self.order('OLD', created=T0 - timedelta(days=1))
        self.assertEqual(self.enrich('REAL', 'PRAC', 'OLD'), {'REAL': 'in_position', 'PRAC': 'aged', 'OLD': 'aged'})
        self.u.sim_enabled = 1
        self.assertEqual(self.enrich('REAL', 'PRAC', 'OLD'), {'REAL': 'aged', 'PRAC': 'in_position', 'OLD': 'aged'})

    def verdicts(self):
        with patch.object(self.sc, 'now_ist', return_value=self.now):
            return self.sc.auto_verdicts(self.db, self.u, 'orb')

    def test_a_note_that_claims_an_order_needs_one_in_this_book_today(self):
        day = self.now.date().isoformat()
        for sym, code in (('REAL', 'placed'), ('PRAC', 'placed'), ('PRAC2', 'in_position'), ('RR', 'reward_risk'),
                          ('STOP', 'stopped_today')):
            self.db.add(AutoVerdict(user_id=self.u.id, day=day, strategy='orb', symbol=sym, side='LONG', code=code, reason='x'))
        self.order('REAL'); self.order('PRAC', sim=1); self.order('PRAC2', sim=1)
        self.order('STOP', status='closed')
        got = self.verdicts()
        # "placed" needs an order in this book; a REFUSAL (in position, stopped today, ...) is the engine's real reason
        # for not trading and is never hidden (reviewer r2 C) - PRAC2's in_position stays.
        self.assertEqual(sorted(got), ['PRAC2', 'REAL', 'RR', 'STOP'])
        self.u.sim_enabled = 1
        self.assertEqual(sorted(self.verdicts()), ['PRAC', 'PRAC2', 'RR', 'STOP'])

    def test_a_refusal_reason_is_never_hidden(self):
        day = self.now.date().isoformat()
        for sym, code in (('MAX', 'max_trades'), ('STP', 'stopped_today'), ('PND', 'pending'), ('POS', 'in_position')):
            self.db.add(AutoVerdict(user_id=self.u.id, day=day, strategy='orb', symbol=sym, side='LONG', code=code, reason='x'))
            self.order(sym, sim=1, status='closed')               # only PRACTICE rows behind them
        self.assertEqual(sorted(self.verdicts()), ['MAX', 'PND', 'POS', 'STP'])

    def test_yesterdays_note_is_not_todays(self):
        self.db.add(AutoVerdict(user_id=self.u.id, day='2026-12-16', strategy='orb', symbol='RR', side='LONG',
                                code='reward_risk', reason='x'))
        self.db.commit()
        self.assertEqual(self.verdicts(), {})


class StaleSnapshotNeverShownTest(unittest.TestCase):
    """Item 12: compute_pnl's broad except must not leave an unchecked (maybe previous-session) snapshot on screen."""

    def test_a_failure_while_preparing_the_live_figures_drops_the_snapshot_and_says_so(self):
        db = mkdb(); u = user(db)
        stale = {'eq_realized': 999.0, 'eq_unrealized': 0.0, 'eq_per_symbol': {'X': {}}, 'as_of': '2026-12-16T09:00:00'}
        with ctx(), patch('server.scanners._own_broker', return_value=mock.Mock(app_id='APP')), \
                patch('server.broker_orders.broker_pnl_cached', return_value=stale), \
                patch.object(fyers_pnl, 'broker_state', side_effect=RuntimeError('boom')):
            p = trading.compute_pnl(db, u, 'live')
        self.assertIsNone(p['broker_pnl'])
        self.assertTrue(p['fyers_error'])

    def test_a_failure_after_the_snapshot_was_vetted_keeps_it(self):
        db = mkdb(); u = user(db)
        snap = {'eq_realized': 10.0, 'eq_unrealized': 0.0, 'eq_per_symbol': {'X': {}}}
        with ctx(), patch('server.scanners._own_broker', return_value=mock.Mock(app_id='APP')), \
                patch('server.broker_orders.broker_pnl_cached', return_value=snap), \
                patch.object(fyers_pnl, 'broker_state', return_value='ok'), \
                patch.object(fyers_pnl, 'persist_session_snapshot'), \
                patch.object(fyers_pnl, 'display_snapshot', return_value=snap), \
                patch.object(fyers_pnl, 'today_row', return_value=None), \
                patch.object(fyers_pnl, 'refresh_async', side_effect=RuntimeError('boom')):
            p = trading.compute_pnl(db, u, 'live')
        self.assertTrue(p['fyers_error'])
        self.assertIsNotNone(p['broker_pnl'])

    def test_no_error_flag_when_all_is_well(self):
        db = mkdb(); u = user(db)
        with ctx():
            self.assertFalse(trading.compute_pnl(db, u, 'live')['fyers_error'])


class SmcSessionDateTest(unittest.TestCase):
    """F-A11: before the first live bar the newest bars in the SMC buffer are YESTERDAY's."""
    SYM = 'NSE:X-EQ'

    @staticmethod
    def sess(day, vol, n=75):
        from radar.models import Candle
        t0 = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
        return [Candle(t0 + timedelta(minutes=5 * i), 100, 101 + (day.day % 3), 99, 100.5, vol) for i in range(n)]

    def engine(self):
        from radar.models import Instrument
        from radar.smc_engine import SMCEngine
        cfg = json.load(open(Path(__file__).resolve().parent.parent / 'config.json'))
        smc = SMCEngine([Instrument(symbol=self.SYM)], dict(cfg))
        smc.session_clock = 'wall'                    # the real scanner's engine (radar/service.py)
        smc.load_historical_candles(self.SYM, self.sess(date(2026, 12, 15), 1000) + self.sess(date(2026, 12, 16), 1000)
                                    + self.sess(date(2026, 12, 17), 3000))
        return smc, cfg

    def stack(self, st, cfg, **kw):
        from radar import rvol as R
        from radar.confluence_stack import compute_confluence_stack
        return compute_confluence_stack(st, 'LONG', rvol_cfg=R.RvolConfig.from_config(cfg, mode=cfg.get('smc_rvol_mode')), **kw)

    def test_seeds_do_not_set_the_live_date_and_the_first_live_bar_does(self):
        from radar.models import Candle
        smc, _ = self.engine()
        st = smc.states[self.SYM]
        self.assertIsNone(getattr(st, 'live_session_date', None))
        smc.process_candle(self.SYM, Candle(datetime(2026, 12, 18, 9, 15, tzinfo=IST), 100, 101, 99, 100.5, 500))
        self.assertEqual(st.live_session_date, date(2026, 12, 18))

    def test_before_the_first_live_bar_todays_fields_are_empty_and_pivots_are_yesterdays(self):
        from radar import indicators
        smc, cfg = self.engine()
        st = smc.states[self.SYM]
        old = self.stack(st, cfg)                                             # a direct caller: as before
        self.assertIsNotNone(old['vp']); self.assertIsNotNone(old['rvol_cum'])   # yesterday's, shown as "today"
        new = self.stack(st, cfg, session_date=getattr(st, 'live_session_date', None))
        self.assertIsNone(new['vp']); self.assertIsNone(new['rvol_cum'])
        y = [c for c in st.candles if c.at.date() == date(2026, 12, 17)]
        self.assertEqual(new['pivots'], indicators.fib_pivots(max(c.high for c in y), min(c.low for c in y), y[-1].close))
        self.assertNotEqual(new['pivots'], old['pivots'])                     # old: the day BEFORE yesterday's
        self.assertIsNotNone(new['rsi'])

    def test_once_a_live_bar_is_in_the_buffer_today_is_today(self):
        from radar.models import Candle
        smc, cfg = self.engine()
        st = smc.states[self.SYM]
        for i in range(6):
            smc.process_candle(self.SYM, Candle(datetime(2026, 12, 18, 9, 15, tzinfo=IST) + timedelta(minutes=5 * i),
                                                100, 101, 99, 100.5, 1000))
        new = self.stack(st, cfg, session_date=st.live_session_date)
        self.assertEqual(new, self.stack(st, cfg))                            # same as the buffer's own "today"
        self.assertIsNotNone(new['vp']); self.assertIsNotNone(new['rvol_cum'])

    def test_the_engine_passes_its_session_date(self):
        from radar import confluence_stack
        from radar.models import Tick
        smc, _ = self.engine()
        seen = {}
        real = confluence_stack.compute_confluence_stack

        def spy(state, side=None, **kw):
            seen.update(kw)
            return real(state, side, **kw)
        pre_open = datetime(2026, 12, 18, 9, 10, tzinfo=IST)
        with patch.object(confluence_stack, 'compute_confluence_stack', spy), \
                patch('radar.smc_engine.now_ist', return_value=pre_open), \
                patch('radar.smc_engine.calculate_smc_score', return_value=80):      # (flat test bars score nothing)
            smc.process_tick(self.SYM, Tick(self.SYM, 100.4, pre_open, 0))
        self.assertTrue(seen, 'the seeded buffer (225 bars) must evaluate an opportunity on a tick')
        # 09:10, before the session opens: no session "today" yet -> today's fields empty, pivots from 17 Dec
        self.assertIsNone(seen['session_date'])
        self.assertIs(seen['config'], smc.config)
        opp = smc.states[self.SYM].opportunity
        self.assertIsNone(opp.confluence['vp']); self.assertIsNone(opp.confluence['rvol_cum'])

    def test_after_a_mid_session_restart_todays_seeded_bars_are_today(self):
        from radar.models import Tick
        smc, _ = self.engine()
        smc.load_historical_candles(self.SYM, self.sess(date(2026, 12, 15), 1000) + self.sess(date(2026, 12, 16), 1000)
                                    + self.sess(date(2026, 12, 17), 3000) + self.sess(date(2026, 12, 18), 2000, n=20))
        now = datetime(2026, 12, 18, 10, 56, tzinfo=IST)
        with patch('radar.smc_engine.now_ist', return_value=now), patch('radar.smc_engine.calculate_smc_score', return_value=80):
            smc.process_tick(self.SYM, Tick(self.SYM, 100.4, now, 0))
        opp = smc.states[self.SYM].opportunity
        self.assertIsNotNone(opp.confluence['vp'])                            # 20 bars of today, seeded, no live bar yet

    def test_an_engine_up_overnight_does_not_show_yesterday_as_today(self):
        # Reviewer r1: the process stayed up through 17 Dec (live bars) into the morning of 18 Dec.
        from radar.models import Candle, Tick
        smc, _ = self.engine()
        smc.load_historical_candles(self.SYM, self.sess(date(2026, 12, 15), 1000) + self.sess(date(2026, 12, 16), 1000))
        with patch('radar.smc_engine.now_ist', return_value=datetime(2026, 12, 17, 15, 25, tzinfo=IST)):
            for c in self.sess(date(2026, 12, 17), 3000):
                smc.process_candle(self.SYM, c)
        st = smc.states[self.SYM]
        self.assertEqual(st.live_session_date, date(2026, 12, 17))
        for hhmm in ((9, 16), (8, 50)):                                       # after the open, and before it
            now = datetime(2026, 12, 18, *hhmm, tzinfo=IST)
            with patch('radar.smc_engine.now_ist', return_value=now), patch('radar.smc_engine.calculate_smc_score', return_value=80):
                smc.process_tick(self.SYM, Tick(self.SYM, 100.4, now, 0))
            opp = st.opportunity
            self.assertIsNone(opp.confluence['vp'], hhmm); self.assertIsNone(opp.confluence['rvol_cum'], hhmm)

    def test_a_replay_engine_keeps_the_candle_clock(self):
        # Practice replay / backtests run on past dates: "today" is the date of the latest replayed candle.
        from radar.models import Candle, Tick
        from radar.smc_engine import SMCEngine
        self.assertEqual(SMCEngine.session_clock, 'candles')                 # the default for every other engine
        smc, _ = self.engine()
        smc.session_clock = 'candles'
        for i in range(6):
            smc.process_candle(self.SYM, Candle(datetime(2026, 12, 18, 9, 15, tzinfo=IST) + timedelta(minutes=5 * i),
                                                100, 101, 99, 100.5, 1000))
        with patch('radar.smc_engine.now_ist', return_value=datetime(2026, 12, 21, 20, 0, tzinfo=IST)), \
                patch('radar.smc_engine.calculate_smc_score', return_value=80):      # replayed days later
            smc.process_tick(self.SYM, Tick(self.SYM, 100.4, datetime(2026, 12, 18, 9, 45, tzinfo=IST), 0))
        self.assertIsNotNone(smc.states[self.SYM].opportunity.confluence['vp'])

    def test_the_real_scanner_uses_the_wall_clock(self):
        src = (Path(__file__).resolve().parent.parent / 'radar' / 'service.py').read_text()
        self.assertIn("smc_engine.session_clock = 'wall'", src)

    def test_volume_profile_bins_come_from_config(self):
        from radar import confluence_stack
        smc, cfg = self.engine()
        st = smc.states[self.SYM]
        seen = []
        real = confluence_stack.volume_profile.volume_profile
        with patch.object(confluence_stack.volume_profile, 'volume_profile', side_effect=lambda c, bins=0: seen.append(bins) or real(c, bins=bins)):
            self.stack(st, cfg, config={'vp_bins': 24})
            self.stack(st, cfg)                                               # no config: the old 20
            self.stack(st, cfg, config={})
        self.assertEqual(seen, [24, 20, 20])


if __name__ == '__main__':
    unittest.main()


class PerUserDailyDmTest(unittest.TestCase):
    """Reviewer r2 E: one user's failure never aborts the loop, and a retry never re-sends a DM already sent today."""

    def setUp(self):
        from server.models import AlertConfig
        self.db = db = mkdb()
        for uid in (1, 2, 3):
            db.add(User(id=uid, household_id=1, email=f'u{uid}@x', name=f'U{uid}', trading_mode='paper'))
            db.add(AlertConfig(user_id=uid, telegram_token_enc=b'enc', telegram_chat_id=f'chat{uid}'))
            db.add(Order(user_id=uid, status='closed', mode='paper', sim=0, closed_at=datetime.now(timezone.utc), pnl=10.0 * uid))
        db.commit()

    def test_a_failure_for_one_user_does_not_stop_the_others_and_a_retry_sends_only_the_missing(self):
        real = notifications._today_pnl
        broken = {2}

        def today_pnl(db, u):
            if u.id in broken:
                raise RuntimeError('db hiccup for user 2')
            return real(db, u)
        sent_to = []
        with mock.patch('server.crypto.decrypt', return_value='tok'), \
                mock.patch.object(notifications, '_today_pnl', side_effect=today_pnl), \
                mock.patch.object(notifications, 'send_telegram', side_effect=lambda t, token, chat_id: sent_to.append(chat_id) or {'ok': True}):
            done, failed = set(), []
            n = notifications.notify_user_daily_pnl(self.db, skip=done, on_sent=done.add, failed=failed)
            self.assertEqual((n, sorted(sent_to), failed), (2, ['chat1', 'chat3'], [2]))
            broken.clear()
            failed = []
            n = notifications.notify_user_daily_pnl(self.db, skip=done, on_sent=done.add, failed=failed)
        self.assertEqual((n, sorted(sent_to), failed), (1, ['chat1', 'chat2', 'chat3'], []))   # user 2 only, once

    def test_the_scheduler_remembers_who_was_sent_and_retries_only_the_rest(self):
        from server import scheduler as S
        S._done.clear()
        today = now_ist().date().isoformat()
        seen = []

        def users(db, skip=None, on_sent=None, failed=None):
            for uid in (1, 2):
                if uid in skip:
                    continue
                if uid == 2 and seen.count(2) < 2:              # user 2 fails on the first two runs
                    seen.append(uid); failed.append(uid); continue
                seen.append(uid); on_sent(uid)
            return 0
        with mock.patch.object(S, '_save_done'), mock.patch.object(S, 'SessionLocal', lambda: mock.MagicMock()), \
                mock.patch('server.notifications.notify_user_daily_pnl', users), \
                mock.patch('server.notifications.notify_daily_pnl', return_value=True):
            self.assertFalse(S._daily_pnl_summary())
            self.assertEqual(S._done.get('pnl_dm:1'), today)
            self.assertFalse(S._daily_pnl_summary())
            self.assertTrue(S._daily_pnl_summary())
        self.assertEqual(seen.count(1), 1)                       # user 1: DMed once across three runs
        self.assertEqual(S._done.get('pnl_users'), today)
