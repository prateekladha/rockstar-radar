"""FYERS's own day figures for live accounts (server/fyers_pnl.py): stored once per user per day, fetched lazily and
bounded, final only when both FYERS reports agree on a finished day; the Insights groups add up to FYERS's total."""
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server import broker_orders as bo
from server import fyers_pnl as fp
from server.models import Base, FyersDayPnl, Order, SwingOrder, User

SAT = datetime(2026, 12, 19, 10, 0, tzinfo=IST)             # Saturday: off-market, the bulk backfill may run
THU = datetime(2026, 12, 17, 11, 0, tzinfo=IST)             # Thursday, market open
D17, D16, D15, D14, D11, D10 = (date(2026, 12, d) for d in (17, 16, 15, 14, 11, 10))


def fill(order, sym, side, qty, price, n, product='Intraday', when='16-Dec-2026 09:20:00'):
    return {'orderNumber': order, 'tradeNumber': str(n), 'symbol': f'NSE:{sym}-EQ', 'side': side, 'traded_qty': qty,
            'trade_price': price, 'trade_value': qty * price, 'orderDateTime': when, 'product_type': product}


class FakeReports:
    """The FYERS report methods, shaped as verified on the owner's account (2026-12-17)."""
    def __init__(self):
        self.calls = []
        self.realised = {'2026-12-16': ([{'symbol_name': 'NSE:CIPLA-EQ', 'realized_pnl': 2995.5, 'buy_qty': 10,
                                          'buy_rate': 100.0, 'sell_qty': 10, 'sell_rate': 399.55,
                                          'segment_name': 'NSE_CASH'},
                                         {'symbol_name': 'NSE:ITC-EQ', 'realized_pnl': 200.0, 'buy_qty': 10,
                                          'buy_rate': 380.0, 'sell_qty': 10, 'sell_rate': 400.0,
                                          'segment_name': 'NSE_CASH'}],
                                        {'gross_pnl': 3195.5, 'charges': 801.49, 'net_pnl': 2394.01})}
        self.charges = {'2026-12-16': 801.49}
        self.trades = {'2026-12-16': [fill('APP1', 'CIPLA', 1, 10, 100.0, 1),
                                      fill('HAND9', 'CIPLA', -1, 2, 399.0, 2, when='16-Dec-2026 15:15:15'),
                                      fill('HANDCNC', 'ITC', -1, 10, 400.0, 3, product='CNC')]}
        self.book = []
        self.ignore_page = False

    def realised_profit_history(self, data):
        self.calls.append(('realised', data['from_date'], data['to_date']))
        rows, summary = [], {}
        for day, (r, sm) in self.realised.items():
            if data['from_date'] <= day <= data['to_date']:
                rows, summary = rows + r, sm
        return {'s': 'ok', 'data': rows, 'summary_data': summary}

    def charges_history(self, data):
        self.calls.append(('charges', data['from_date'], data['to_date']))
        out = []
        for day, total in self.charges.items():
            if data['from_date'] <= day <= data['to_date']:
                y, m, d = map(int, day.split('-'))
                out.append({'trade_date': int(datetime(y, m, d, tzinfo=IST).timestamp() * 1000), 'total': total,
                            'brokerage': 40.0, 'stt': 500.0, 'gst': 7.2, 'turnover': 100000.0})
        return {'s': 'ok', 'data': out, 'summary_data': {}}

    def tradehistory(self, data):
        self.calls.append(('trades', data['from_date'], data['to_date'], data.get('page_no')))
        rows = [t for day, ts in self.trades.items() if data['from_date'] <= day <= data['to_date'] for t in ts]
        if self.ignore_page:
            return {'s': 'ok', 'data': rows[:100]}
        p = data.get('page_no', 1)
        return {'s': 'ok', 'data': rows[(p - 1) * 100:p * 100]}

    def tradebook(self):
        self.calls.append(('tradebook',))
        return {'s': 'ok', 'tradeBook': list(self.book)}


class FyersPnlTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool,
                                    future=True)
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()
        self.fy = FakeReports()
        bo._GOVS.clear(); bo._BREAKERS.clear()
        fp._LAST_RUN.clear(); fp._RUNNING.clear(); fp._STATUS.clear()
        self._patches = [patch.object(bo, '_model', return_value=self.fy),
                         patch.object(bo, '_valkey_client', return_value=None),
                         patch.object(bo, '_DATA_PER_MIN', 10 ** 6), patch.object(bo, '_DATA_PER_SEC', 10 ** 6)]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.db.close(); self.engine.dispose()

    def run_refresh(self, frm=D10, to=D16, now=SAT):
        return fp.refresh(self.db, self.user, 'A', 'T', frm, to, now=now, gap=0)

    def later(self):
        """Let the re-check window pass for every stored row."""
        for r in self.db.query(FyersDayPnl).all():
            r.fetched_at = datetime.utcnow() - timedelta(seconds=fp.RECHECK_SECONDS + 5)
        self.db.commit()

    def row(self, d):
        self.db.expire_all()
        return fp.stored(self.db, self.user, d, d).get(d.isoformat())

    def app_row(self, day, gross, source='auto', oid='APP1'):
        closed = datetime(day.year, day.month, day.day, 9, 0)          # 14:30 IST
        o = Order(user_id=self.user.id, symbol='NSE:CIPLA-EQ', side='LONG', qty=10, entry=100.0, mode='live',
                  status='closed', source=source, broker_order_id=oid, closed_at=closed, gross_pnl=gross, pnl=gross)
        self.db.add(o); self.db.commit()
        return o

    # ---- what a stored day holds --------------------------------------------------------------------------
    def test_a_past_day_is_stored_with_fyers_gross_actual_charges_and_net(self):
        self.app_row(D16, 3000.0)
        self.run_refresh()
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.net, r.final), (3195.5, 801.49, 2394.01, 1))
        self.assertEqual(r.per_symbol[0]['symbol'], 'CIPLA')
        self.assertEqual(r.charges_breakdown['stt'], 500.0)

    def test_hand_placed_are_the_intraday_fills_that_are_not_the_apps_and_delivery_is_split_out(self):
        self.app_row(D16, 3000.0)
        self.run_refresh()
        r = self.row(D16)
        self.assertEqual([(t['symbol'], t['qty']) for t in r.manual_trades], [('CIPLA', 2)])    # HAND9 only
        self.assertEqual(r.swing_gross, 200.0)                         # ITC was traded only as delivery (CNC)

    def test_a_replaced_legs_fill_is_still_the_apps(self):
        o = self.app_row(D16, 3000.0)
        o.stop_order_id = 'OLDSTOP'; self.db.commit()
        o.stop_order_id = None; self.db.commit()                       # the leg was dropped / replaced
        o.stop_order_id = 'NEWSTOP'; self.db.commit()
        self.assertEqual(set(self.db.get(Order, o.id).past_order_ids.split(',')), {'APP1', 'OLDSTOP', 'NEWSTOP'})
        self.fy.trades['2026-12-16'].append(fill('OLDSTOP', 'CIPLA', -1, 4, 95.0, 9))
        self.run_refresh()
        self.assertEqual([t['qty'] for t in self.row(D16).manual_trades], [2])

    def test_the_list_of_past_ids_is_bounded_and_keeps_the_entry_and_the_latest(self):
        from server import models
        o = self.app_row(D16, 1.0)
        for i in range(1000):
            o.stop_order_id = f'S{i}'
        self.db.commit()
        ids = self.db.get(Order, o.id).past_order_ids.split(',')
        self.assertEqual(len(ids), models._PAST_IDS_MAX)
        self.assertEqual((ids[0], ids[-1]), ('APP1', 'S999'))

    def test_bulk_updates_in_the_engine_only_ever_write_markers_not_order_ids(self):
        import re, pathlib
        src = pathlib.Path(models_file := __import__('server.order_engine', fromlist=['x']).__file__).read_text()
        for m in re.finditer(r"\.update\(\{([^}]*)\}", src):
            for key, val in re.findall(r"'(\w*order_id)':\s*([^,}]+)", m.group(1)):
                self.assertIn(val.strip(), ('_EXIT_WANTED', '_EXIT_UNCONFIRMED', 'None'), (key, val))

    def test_recording_past_ids_can_never_break_setting_an_order_id(self):
        o = self.app_row(D16, 1.0)
        self.db.expunge(o)                                              # detached: its attributes can't be loaded
        self.db.expire_all()
        with patch.object(Order, 'past_order_ids', new_callable=lambda: property(lambda s: 1 / 0)):
            o.stop_order_id = 'S1'                                      # must not raise
        self.assertEqual(o.stop_order_id, 'S1')

    def test_a_live_swing_order_is_the_apps(self):
        self.db.add(SwingOrder(user_id=self.user.id, day='2026-12-15', symbol='NSE:CIPLA-EQ', side='SELL', qty=2,
                               mode='live', status='filled', broker_order_id='HAND9')); self.db.commit()
        self.assertIn('HAND9', fp._app_order_ids(self.db, self.user))

    def test_today_uses_the_trade_books_order_tags(self):
        evening = THU.replace(hour=16)
        self.fy.realised['2026-12-17'] = ([{'symbol_name': 'NSE:X-EQ', 'realized_pnl': 10.0}], {'gross_pnl': 10.0})
        self.fy.trades['2026-12-17'] = [fill('T1', 'X', 1, 1, 100.0, 1), fill('T2', 'X', -1, 1, 110.0, 2),
                                        fill('T3', 'X', 1, 1, 100.0, 3)]
        self.fy.book = [{'orderNumber': 'T1', 'orderTag': '1:rr7'}, {'orderNumber': 'T2', 'orderTag': '1:rr7x1'},
                        {'orderNumber': 'T3', 'orderTag': '1:SymDet'}]
        self.run_refresh(frm=D17, to=D17, now=evening)
        r = self.row(D17)
        self.assertEqual(len(r.manual_trades), 1)                      # only T3 is hand-placed
        self.assertEqual(r.final, 0)                                   # today is never final

    def test_today_is_still_stored_when_the_trade_book_cannot_be_read(self):
        evening = THU.replace(hour=16)
        self.fy.realised['2026-12-17'] = ([{'symbol_name': 'NSE:X-EQ', 'realized_pnl': 10.0}], {'gross_pnl': 10.0})
        self.fy.tradebook = Mock(side_effect=RuntimeError('boom'))
        self.assertEqual(self.run_refresh(frm=D17, to=D17, now=evening), 1)
        self.assertEqual(self.row(D17).gross, 10.0)

    def test_a_report_the_installed_sdk_does_not_have_is_unavailable_not_a_crash(self):
        class Old:                                                      # an SDK without the charges report
            pass
        with patch.object(bo, '_model', return_value=Old()):
            with self.assertRaises(bo.OrderError):
                bo.fetch_charges_report('A', 'T', from_date='2026-12-16', to_date='2026-12-16')
            self.assertEqual(self.run_refresh(), 0)

    # ---- when a day is final ----------------------------------------------------------------------------------
    def test_not_final_when_the_two_reports_disagree_on_charges(self):
        self.fy.charges['2026-12-16'] = 750.0
        self.run_refresh()
        r = self.row(D16)
        self.assertEqual((r.final, r.charges), (0, 750.0))
        self.assertIn('differ', r.notes)

    def test_not_final_before_eight_the_next_morning(self):
        self.run_refresh(frm=D16, to=D16, now=THU.replace(hour=7))
        self.assertEqual(self.row(D16).final, 0)
        self.later()
        self.run_refresh(frm=D16, to=D16, now=THU.replace(hour=8, minute=5))
        self.assertEqual(self.row(D16).final, 1)

    def test_a_day_with_a_charges_row_but_no_realised_rows_stays_provisional(self):
        self.fy.charges['2026-12-15'] = 120.0
        self.run_refresh()
        r = self.row(D15)
        self.assertEqual((r.gross, r.charges, r.net, r.final), (None, 120.0, None, 0))   # never a "FYERS 0"

    def test_not_final_when_the_rows_do_not_add_up_to_the_reports_own_total(self):
        rows, sm = self.fy.realised['2026-12-16']
        self.fy.realised['2026-12-16'] = (rows[:1], sm)                             # P7: a partial list of rows
        self.run_refresh()
        self.assertEqual(self.row(D16).final, 0)
        self.assertIn('incomplete', self.row(D16).notes)

    def test_not_final_when_both_reports_say_zero_charges_on_a_traded_day(self):
        rows, sm = self.fy.realised['2026-12-16']
        self.fy.realised['2026-12-16'] = (rows, dict(sm, charges=0.0)); self.fy.charges['2026-12-16'] = 0.0   # P6
        self.run_refresh()
        self.assertEqual(self.row(D16).final, 0)

    def test_a_final_day_is_never_fetched_again_or_changed(self):
        self.run_refresh()
        n = len(self.fy.calls)
        self.later()
        self.assertNotIn(D16, fp.wanted(self.db, self.user, D10, D16, SAT))
        self.run_refresh(frm=D16, to=D16)
        self.assertEqual(len(self.fy.calls), n)
        self.assertFalse(fp._save(self.db, self.user, '2026-12-16', {'gross': 1.0}))
        self.assertEqual(self.row(D16).gross, 3195.5)

    def test_save_updates_the_row_another_pod_inserted_at_the_same_moment(self):
        from sqlalchemy.exc import IntegrityError
        real_commit, calls = self.db.commit, []

        def commit():
            calls.append(1)
            if len(calls) == 1:                                         # our INSERT loses the race on the unique key
                self.db.rollback()
                other = FyersDayPnl(user_id=self.user.id, day='2026-12-14', gross=1.0)
                self.db.add(other); real_commit()
                raise IntegrityError('insert', {}, Exception('unique'))
            return real_commit()
        with patch.object(self.db, 'commit', side_effect=commit):
            self.assertTrue(fp._save(self.db, self.user, '2026-12-14', {'gross': 2.0, 'final': 0}))
        self.db.expire_all()
        rows = self.db.query(FyersDayPnl).filter_by(user_id=self.user.id, day='2026-12-14').all()
        self.assertEqual([r.gross for r in rows], [2.0])                # one row, ours written onto theirs

    # ---- re-reading a final day ------------------------------------------------------------------------------------
    def test_a_final_day_is_read_once_more_a_week_later_and_updated_if_fyers_changed_it(self):
        self.run_refresh(frm=D16, to=D16, now=THU)
        self.assertEqual((self.row(D16).final, self.row(D16).reverified), (1, 0))
        week = SAT + timedelta(days=7)                                  # Sat 26 Dec: d+10, off-market
        self.assertNotIn(D16, fp.wanted(self.db, self.user, D16, D16, SAT))          # not yet due (d+3)
        self.assertIn(D16, fp.wanted(self.db, self.user, D16, D16, week))
        rows, sm = self.fy.realised['2026-12-16']
        rows = [dict(rows[0], realized_pnl=2895.5), rows[1]]
        self.fy.realised['2026-12-16'] = (rows, dict(sm, gross_pnl=3095.5, charges=811.49))
        self.fy.charges['2026-12-16'] = 811.49                          # FYERS revised the day
        self.run_refresh(frm=D16, to=D16, now=week)
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.net, r.final, r.reverified), (3095.5, 811.49, 2284.01, 1, 1))
        self.assertIn('changed at FYERS', r.notes)
        self.assertNotIn(D16, fp.wanted(self.db, self.user, D16, D16, week + timedelta(days=7)))   # once only

    def test_the_re_verification_leaves_an_unchanged_day_alone(self):
        self.run_refresh(frm=D16, to=D16, now=THU)
        self.run_refresh(frm=D16, to=D16, now=SAT + timedelta(days=7))
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.final, r.reverified, r.notes), (3195.5, 801.49, 1, 1, None))

    def test_asking_to_re_read_a_day_changes_nothing_until_fyers_answers_with_a_final_quality_read(self):
        self.run_refresh(frm=D16, to=D16, now=THU)
        with patch.object(fp, 'broker_state', return_value='ok'), patch.object(fp, 'refresh_async', return_value=True) as ra:
            self.assertEqual(fp.request_reread(self.db, self.user, '2026-12-16'), 'queued')
            self.assertEqual(fp.request_reread(self.db, self.user, '2026-11-02'), 'none')     # nothing stored: nothing to do
        self.assertEqual(ra.call_args.kwargs, {'slot': 'reread', 'only': {D16}})
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.final, r.notes), (3195.5, 801.49, 1, None))   # untouched, no note added
        self.assertEqual(fp.wanted(self.db, self.user, D16, D16, THU, only={D16}), [D16])      # even in market hours

    def test_a_re_read_request_that_cannot_run_leaves_the_day_as_it_is(self):
        self.run_refresh(frm=D16, to=D16, now=THU)                                   # pC C1
        with patch.object(fp, 'broker_state', return_value='no_login'), patch.object(fp, 'refresh_async') as ra:
            self.assertEqual(fp.request_reread(self.db, self.user, '2026-12-16'), 'no_login')
            ra.assert_not_called()
        with patch.object(fp, 'broker_state', return_value='ok'), patch.object(fp, 'refresh_async', return_value=False):
            self.assertEqual(fp.request_reread(self.db, self.user, '2026-12-16'), 'busy')   # throttled / already running
            self.assertEqual(fp.request_reread(self.db, self.user, '2026-12-16'), 'busy')
        r = self.row(D16)
        self.assertEqual((r.gross, r.final, r.confirmed, r.notes), (3195.5, 1, 0, None))

    def test_a_re_read_that_comes_back_empty_keeps_the_final_days_figures(self):
        self.run_refresh(frm=D16, to=D16, now=THU)                                   # pC C2 / C3
        saved = dict(self.fy.realised), dict(self.fy.charges), dict(self.fy.trades)
        self.fy.realised.clear()                                                     # realised empty, charges listed
        self.assertEqual(fp.refresh(self.db, self.user, 'A', 'T', D16, D16, now=THU, gap=0, only={D16}), 1)
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.net, r.final), (3195.5, 801.49, 2394.01, 1))
        self.fy.charges.clear(); self.fy.trades.clear()                              # all three reports empty
        fp.refresh(self.db, self.user, 'A', 'T', D16, D16, now=THU, gap=0, only={D16})
        fp.refresh(self.db, self.user, 'A', 'T', D16, D16, now=SAT, gap=0, only={D16})
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.net, r.final), (3195.5, 801.49, 2394.01, 1))   # never a hidden zero
        row = fp.day_view(self.db, self.user, D10, D16, now=SAT)['days'][0]
        self.assertEqual((row['gross'], row['source']), (3195.5, 'fyers'))
        self.fy.realised, self.fy.charges, self.fy.trades = saved

    def test_a_re_read_of_final_quality_that_differs_replaces_the_figures_and_says_so(self):
        self.run_refresh(frm=D16, to=D16, now=THU)
        rows, sm = self.fy.realised['2026-12-16']
        self.fy.realised['2026-12-16'] = ([dict(rows[0], realized_pnl=2895.5), rows[1]], dict(sm, gross_pnl=3095.5, charges=811.49))
        self.fy.charges['2026-12-16'] = 811.49
        fp.refresh(self.db, self.user, 'A', 'T', D16, D16, now=THU, gap=0, only={D16})
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.final, r.reverified), (3095.5, 811.49, 1, 0))   # (the d+7 check still to come)
        self.assertEqual(r.notes.count('changed at FYERS'), 1)

    def test_a_stored_figure_is_never_overwritten_with_nothing(self):
        self.fy.charges['2026-12-16'] = 750.0                                        # provisional: the reports differ
        self.run_refresh(frm=D16, to=D16, now=THU)
        self.assertEqual((self.row(D16).gross, self.row(D16).final), (3195.5, 0))
        self.fy.realised.pop('2026-12-16'); self.later()                             # the next read answers EMPTY
        self.run_refresh(frm=D16, to=D16, now=THU.replace(hour=12))
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.net), (3195.5, 750.0, 2445.5))
        self.assertEqual(r.per_symbol[0]['symbol'], 'CIPLA')

    # ---- days the two reports never agree on: settled by the two-different-days rule ---------------------------------
    def test_a_delivery_buy_only_day_settles_as_charges_only_and_is_not_read_every_half_hour(self):
        self.fy.realised.clear()                                                     # pC C4: charges listed, realised empty forever
        self.fy.trades = {'2026-12-16': [fill('HB1', 'ITC', 1, 10, 400.0, 1, product='CNC'),
                                         fill('HB2', 'SBIN', 1, 5, 800.0, 2, product='CNC')]}    # delivery BUYS only
        self.fy.charges = {'2026-12-16': 45.0}
        self.run_refresh(frm=D16, to=D16, now=THU)
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.final, r.confirmed), (None, 45.0, 0, 1))
        self.later(); self.run_refresh(frm=D16, to=D16, now=THU.replace(hour=14))     # the same day again: no count
        self.assertEqual((self.row(D16).final, self.row(D16).confirmed), (0, 1))
        self.later(); self.run_refresh(frm=D16, to=D16, now=SAT)                      # a later day, d+3
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.net, r.final, r.reverified), (0.0, 45.0, -45.0, 1, 0))
        self.assertIn('charges only', r.notes)
        self.later()
        self.assertNotIn(D16, fp.wanted(self.db, self.user, D16, D16, SAT + timedelta(days=1)))   # settled: not re-read
        v = fp.day_view(self.db, self.user, D10, D16, now=SAT)
        self.assertEqual((v['charges_actual'], v['net_actual'], v['charges_days']), (45.0, -45.0, 1))
        self.assertEqual([(d['day'], d['source'], d['charges']) for d in v['days']], [('2026-12-16', 'fyers', 45.0)])

    def test_a_charges_only_day_is_settled_only_when_its_trade_history_shows_delivery_buys_and_nothing_else(self):
        # pE: a hand INTRADAY day (or a delivery SELL) whose realised report lags must never become "gross 0, final"
        cases = {
            'no fills at all': [],
            'an intraday fill': [fill('H1', 'ITC', 1, 10, 400.0, 1), fill('H2', 'ITC', -1, 10, 380.0, 2)],
            'a delivery sell': [fill('H1', 'ITC', -1, 10, 400.0, 1, product='CNC')],
            'a buy and a sell, delivery': [fill('H1', 'ITC', 1, 10, 400.0, 1, product='CNC'), fill('H2', 'SBIN', -1, 5, 800.0, 2, product='CNC')],
            'an unknown product': [fill('H1', 'ITC', 1, 10, 400.0, 1, product='MARGIN')],
        }
        for label, fills in cases.items():
            with self.subTest(label):
                self.tearDown(); self.setUp()
                self.fy.realised.clear(); self.fy.trades = {'2026-12-16': fills}
                self.fy.charges = {'2026-12-16': 45.0}
                self.run_refresh(frm=D16, to=D16, now=THU); self.later()
                self.run_refresh(frm=D16, to=D16, now=SAT)
                r = self.row(D16)
                self.assertEqual((r.gross, r.final), (None, 0), label)                # not published, never a final zero

    def test_a_charges_only_day_is_not_settled_when_an_intraday_app_order_closed_that_day(self):
        self.fy.realised.clear()
        self.fy.trades = {'2026-12-16': [fill('HB1', 'ITC', 1, 10, 400.0, 1, product='CNC')]}
        self.fy.charges = {'2026-12-16': 45.0}
        self.app_row(D16, 300.0)                                                     # realised P&L must exist: wait for it
        self.run_refresh(frm=D16, to=D16, now=THU); self.later()
        self.run_refresh(frm=D16, to=D16, now=SAT)
        self.assertEqual((self.row(D16).gross, self.row(D16).final), (None, 0))

    def test_charges_that_differ_between_the_two_reports_are_settled_on_the_charges_report_after_two_days(self):
        self.fy.charges['2026-12-16'] = 846.49                                       # pC C5: intraday + a delivery buy
        self.run_refresh(frm=D16, to=D16, now=THU)
        self.assertEqual(self.row(D16).final, 0)
        self.later(); self.run_refresh(frm=D16, to=D16, now=SAT)
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.net, r.final, r.reverified), (3195.5, 846.49, 2349.01, 1, 0))
        self.assertIn("charges-report total (846.49)", r.notes)
        self.assertNotIn('provisional', r.notes)

    def test_charges_are_settled_on_the_charges_report_only_when_the_realised_report_counts_less(self):
        self.fy.charges['2026-12-16'] = 750.0                                        # pE: the charges report is the LOWER one
        self.run_refresh(frm=D16, to=D16, now=THU); self.later()
        self.run_refresh(frm=D16, to=D16, now=SAT)
        r = self.row(D16)
        self.assertEqual((r.charges, r.final), (750.0, 0))                           # its total may be incomplete: provisional
        self.assertIn('provisional', r.notes)

    # ---- long report ranges are not verified on a real account: fall back to shorter ones ------------------------------
    def test_a_long_charges_range_that_fails_is_read_in_pieces_of_a_week(self):
        real = self.fy.charges_history
        asked = []

        def charges_history(data):
            a, b = date.fromisoformat(data['from_date']), date.fromisoformat(data['to_date'])
            asked.append((b - a).days + 1)
            if (b - a).days + 1 > 7:
                return {'s': 'error', 'message': 'range too long'}
            return real(data)
        self.fy.charges_history = charges_history
        self.run_refresh(frm=date(2026, 11, 20), to=D16)
        self.assertEqual((self.row(D16).gross, self.row(D16).final), (3195.5, 1))
        self.assertGreater(asked[0], 7)
        self.assertTrue(all(n <= 7 for n in asked[1:]))
        self.assertEqual(fp.run_status(self.user), {})

    def test_a_long_range_that_comes_back_empty_for_days_the_app_traded_is_asked_again_in_pieces(self):
        self.app_row(D16, 3000.0)
        real = self.fy.charges_history

        def charges_history(data):
            a, b = date.fromisoformat(data['from_date']), date.fromisoformat(data['to_date'])
            return {'s': 'ok', 'data': []} if (b - a).days + 1 > 7 else real(data)
        self.fy.charges_history = charges_history
        self.run_refresh(frm=date(2026, 11, 20), to=D16)
        self.assertEqual((self.row(D16).gross, self.row(D16).charges, self.row(D16).final), (3195.5, 801.49, 1))

    def test_a_failing_range_read_of_empty_days_falls_back_to_single_days(self):
        real = self.fy.realised_profit_history

        def realised(data):
            if data['from_date'] != data['to_date']:
                return {'s': 'error', 'message': 'range not supported'}
            return real(data)
        self.fy.realised_profit_history = realised
        self.run_refresh()                                                           # 10..15 Dec are not in the charges report
        self.assertEqual(self.row(D16).final, 1)
        self.assertIsNotNone(self.row(D15))                                          # read day by day instead
        self.assertEqual(fp.run_status(self.user), {})

    def test_a_failing_broker_costs_a_few_calls_a_run_not_one_per_day(self):
        calls = []                                                                   # pE: a rejected token / an outage, 90 days asked

        def down(data):
            calls.append(data)
            return {'s': 'error', 'message': 'token rejected'}
        self.fy.charges_history = self.fy.realised_profit_history = self.fy.tradehistory = down
        self.assertEqual(self.run_refresh(frm=date(2026, 9, 20), to=D16), 0)
        self.assertLessEqual(len(calls), 4)
        self.assertGreater(fp.run_status(self.user)['unread'], 40)                   # the rest is reported unread

    def test_a_failed_day_read_ends_a_run_that_had_started_well(self):
        self.fy.charges = {d.isoformat(): 10.0 for d in (D16, D15, D14, D11, D10)}
        real, n = self.fy.realised_profit_history, []

        def realised(data):
            n.append(1)
            return real(data) if len(n) == 1 else {'s': 'error', 'message': 'down'}
        self.fy.realised_profit_history = realised
        self.run_refresh()
        self.assertEqual(len(n), 2)                                                  # one good, one bad: the run ends there
        self.assertEqual(fp.run_status(self.user)['unread'], 4)                      # 15, 14, 11, 10 Dec left for the next run
        self.assertEqual(sorted(fp.stored(self.db, self.user, D10, D16)), ['2026-12-16'])

    def test_three_failed_calls_in_a_row_give_up_whatever_they_were(self):
        seen = []

        def flaky(data):                                                             # the range fails, pieces fail ...
            seen.append(data)
            return {'s': 'error', 'message': 'down'}
        self.fy.charges_history = flaky
        self.app_row(D16, 3000.0)
        self.assertEqual(self.run_refresh(frm=date(2026, 9, 20), to=D16), 0)
        self.assertEqual(len(seen), fp.MAX_FAILS_IN_A_ROW)                           # range, first piece, its first day: stop
        self.assertEqual(self.fy.calls, [])                                          # no other report was asked

    def test_the_could_not_read_status_goes_away_when_nothing_is_left_to_read(self):
        self.fy.charges_history = Mock(return_value={'s': 'error', 'message': 'down'})   # pE: this pod's run failed ...
        self.run_refresh(frm=D16, to=D16, now=THU)
        self.assertEqual(fp.run_status(self.user)['unread'], 1)
        status = dict(fp._STATUS)
        self.fy.charges_history = FakeReports().charges_history                      # ... another pod then read the day
        self.run_refresh(frm=D16, to=D16, now=THU)
        fp._STATUS.update(status)                                                    # (this pod still remembers its failure)
        v = fp.day_view(self.db, self.user, D16, D16, now=THU)
        self.assertEqual((v['pending_days'], v['unread']), (0, {}))

    def test_the_status_is_shared_through_valkey_with_a_ttl_when_there_is_one(self):
        store = {}
        vk = Mock()
        vk.setex.side_effect = lambda k, ttl, v: store.__setitem__(k, (ttl, v))
        vk.get.side_effect = lambda k: (store.get(k) or (0, None))[1]
        vk.delete.side_effect = lambda k: store.pop(k, None)
        with patch.object(bo, '_valkey_client', return_value=vk):
            fp._set_status(self.user, 7, 'FYERS did not answer for some days')
            fp._STATUS.clear()                                                       # another pod: nothing in memory
            st = fp.run_status(self.user)
            self.assertEqual((st['unread'], st['why']), (7, 'FYERS did not answer for some days'))
            self.assertGreater(list(store.values())[0][0], 0)                        # kept with a TTL
            fp._set_status(self.user, 0)
            self.assertEqual(fp.run_status(self.user), {})

    def test_days_fyers_would_not_answer_for_are_reported_not_left_as_still_to_read(self):
        self.fy.charges_history = Mock(return_value={'s': 'error', 'message': 'down'})
        self.assertEqual(self.run_refresh(), 0)
        st = fp.run_status(self.user)
        self.assertEqual(st['unread'], 5)                                            # 10, 11, 14, 15, 16 Dec
        self.assertEqual(fp.day_view(self.db, self.user, D10, D16, now=SAT)['unread']['unread'], 5)
        self.fy.charges_history = FakeReports().charges_history                      # FYERS is back
        self.run_refresh()
        self.assertEqual(fp.run_status(self.user), {})

    # ---- a zero day is never final on the charges report alone ---------------------------------------------------
    def test_an_empty_charges_reply_for_days_the_app_traded_is_a_failed_run(self):
        self.app_row(D16, 3000.0)
        self.fy.charges = {}
        self.assertEqual(self.run_refresh(), 0)
        self.assertEqual(fp.stored(self.db, self.user, D10, D16), {})

    def test_a_day_missing_from_the_charges_report_is_zero_only_when_found_empty_on_two_different_days(self):
        self.run_refresh()
        r = self.row(D10)
        self.assertEqual((r.gross, r.final, r.confirmed), (None, 0, 1))            # first sighting: no figure at all
        ranged = [c for c in self.fy.calls if c[0] == 'realised' and c[1] != c[2]]
        self.assertTrue(ranged)                                                     # one range read, not one per day
        self.later()
        self.run_refresh()                                                          # the same day again: no count
        self.assertEqual((self.row(D10).final, self.row(D10).confirmed), (0, 1))
        self.later()
        self.run_refresh(now=SAT + timedelta(days=1))                               # a LATER calendar day confirms
        r = self.row(D10)
        self.assertEqual((r.gross, r.charges, r.net, r.final, r.confirmed), (0.0, 0.0, 0.0, 1, 2))
        self.assertEqual(r.reverified, 0)                                           # the d+7 re-read still happens
        self.later()
        self.assertIn(D10, fp.wanted(self.db, self.user, D10, D10, SAT + timedelta(days=8)))

    def test_the_zero_confirmation_is_never_earlier_than_two_days_after(self):
        # P4: a hand-only day whose reports lag the next morning - two runs on the 17th must not zero the 16th.
        self.fy.realised.clear(); self.fy.charges.clear(); self.fy.trades.clear()
        early = THU.replace(hour=8, minute=10)
        self.run_refresh(frm=D16, to=D16, now=early); self.later()
        self.run_refresh(frm=D16, to=D16, now=early.replace(minute=45))
        r = self.row(D16)
        self.assertEqual((r.gross, r.final, r.confirmed), (None, 0, 1))
        self.later()
        self.run_refresh(frm=D16, to=D16, now=early + timedelta(days=1))            # d+2, a second day
        self.assertEqual((self.row(D16).gross, self.row(D16).final), (0.0, 1))

    def test_a_provisional_zero_is_replaced_when_fyers_posts_the_day(self):
        saved = dict(self.fy.realised), dict(self.fy.charges), dict(self.fy.trades)
        self.fy.realised.clear(); self.fy.charges.clear(); self.fy.trades.clear()
        self.run_refresh(frm=D16, to=D16, now=THU.replace(hour=8, minute=10)); self.later()
        self.fy.realised, self.fy.charges, self.fy.trades = saved
        self.run_refresh(frm=D16, to=D16, now=THU.replace(hour=12))
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.final), (3195.5, 801.49, 1))

    # ---- an empty realised reply is "not published yet", never a zero ---------------------------------------------
    def test_today_after_the_close_with_empty_reports_stores_no_figure(self):
        self.app_row(D17, 500.0, oid='T1')                                          # P1
        evening = THU.replace(hour=15, minute=50)
        self.run_refresh(frm=D17, to=D17, now=evening)
        r = self.row(D17)
        self.assertEqual((r.gross, r.charges, r.net, r.final), (None, None, None, 0))
        self.assertIsNone(fp.today_row(self.db, self.user, evening))
        v = fp.day_view(self.db, self.user, D10, D17, now=evening.replace(hour=16, minute=10))
        row = [d for d in v['days'] if d['day'] == '2026-12-17'][0]
        self.assertEqual((row['source'], row['gross'], row['app_gross']), ('app', None, 500.0))
        self.assertEqual(v['total_gross'], 0.0)

    def test_today_with_charges_listed_but_no_realised_rows_has_charges_only(self):
        self.fy.charges['2026-12-17'] = 120.0                                       # P3
        evening = THU.replace(hour=15, minute=50)
        self.run_refresh(frm=D17, to=D17, now=evening)
        t = fp.today_row(self.db, self.user, evening)
        self.assertEqual((t['gross'], t['charges'], t['net'], t['final']), (None, 120.0, None, False))

    def test_today_row_gives_net_only_when_the_realised_report_has_rows(self):
        self.fy.charges['2026-12-17'] = 120.0
        self.fy.realised['2026-12-17'] = ([{'symbol_name': 'NSE:X-EQ', 'realized_pnl': -100.0}], {'gross_pnl': -100.0})
        evening = THU.replace(hour=15, minute=50)
        self.run_refresh(frm=D17, to=D17, now=evening)
        t = fp.today_row(self.db, self.user, evening)
        self.assertEqual((t['gross'], t['charges'], t['net']), (-100.0, 120.0, -220.0))

    def test_yesterday_with_an_empty_realised_reply_is_not_a_fyers_zero(self):
        self.fy.realised.pop('2026-12-16')                                          # charges listed, realised empty
        self.app_row(D16, 300.0)
        self.run_refresh(frm=D16, to=D16, now=THU)
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.net, r.final), (None, 801.49, None, 0))
        row = fp.day_view(self.db, self.user, D10, D16, now=THU)['days'][0]
        self.assertEqual((row['source'], row['gross'], row['charges'], row.get('pending')), ('app', None, 801.49, True))

    def test_a_short_charges_reply_cannot_zero_a_day_that_has_trades(self):
        self.fy.charges = {'2026-12-16': 801.49}                                    # 15 Dec is missing from the reply
        self.fy.realised['2026-12-15'] = ([{'symbol_name': 'NSE:X-EQ', 'realized_pnl': -100.0}], {'gross_pnl': -100.0})
        self.fy.trades['2026-12-15'] = [fill('H1', 'X', 1, 1, 100.0, 1, when='15-Dec-2026 10:00:00')]
        self.run_refresh()
        r = self.row(D15)
        self.assertEqual((r.gross, r.charges, r.final), (-100.0, None, 0))

    def test_a_day_an_app_order_closed_is_never_zeroed(self):
        self.app_row(D15, -50.0, oid='A15')
        self.run_refresh(); self.later(); self.run_refresh(now=SAT + timedelta(days=1))
        r = self.row(D15)
        self.assertEqual((r.gross, r.final), (None, 0))

    def test_charges_requests_are_split_at_the_first_of_april(self):
        self.assertEqual(fp._fy_segments(date(2026, 3, 30), date(2026, 4, 2)),
                         [(date(2026, 3, 30), date(2026, 3, 31)), (date(2026, 4, 1), date(2026, 4, 2))])

    # ---- bounds ---------------------------------------------------------------------------------------------------
    def test_today_is_asked_for_only_after_the_close(self):
        self.assertNotIn(D17, fp.wanted(self.db, self.user, D10, D17, THU))
        self.assertIn(D17, fp.wanted(self.db, self.user, D10, D17, THU.replace(hour=15, minute=50)))

    def test_during_market_hours_only_the_previous_day_is_read(self):
        self.assertEqual(fp.wanted(self.db, self.user, D10, D17, THU), [D16])
        self.assertEqual(fp.wanted(self.db, self.user, D10, D16, SAT), [D16, D15, D14, D11, D10])

    def test_the_bulk_backfill_runs_strictly_outside_the_session(self):
        n = {hm: len(fp.wanted(self.db, self.user, D10, D17, THU.replace(hour=hm[0], minute=hm[1])))
             for hm in ((8, 30), (9, 10), (9, 20), (15, 29), (15, 35), (15, 50))}      # P10
        self.assertEqual(n, {(8, 30): 5, (9, 10): 5, (9, 20): 1, (15, 29): 1, (15, 35): 1, (15, 50): 6})

    def test_a_bulk_run_stops_reading_older_days_when_the_session_opens(self):
        self.fy.charges = {d.isoformat(): 10.0 for d in (D16, D15, D14, D11, D10)}
        clock = [THU.replace(hour=9, minute=10)]
        real = self.fy.realised_profit_history

        def realised(data):
            clock[0] = THU.replace(hour=9, minute=16)                               # the session opens mid-run
            return real(data)
        self.fy.realised_profit_history = realised
        with patch.object(fp, '_bulk_window', side_effect=lambda now: clock[0].strftime('%H:%M') < '09:15'):
            fp.refresh(self.db, self.user, 'A', 'T', D10, D16, now=THU.replace(hour=9, minute=10), gap=0)
        self.assertEqual(sorted(fp.stored(self.db, self.user, D10, D16)), ['2026-12-16'])   # yesterday only

    def test_the_trades_page_refresh_does_not_use_up_the_insights_backfill_slot(self):
        started = []
        with patch.object(fp.threading, 'Thread', side_effect=lambda **kw: started.append(kw) or Mock()), \
                patch('server.order_engine._live_creds', return_value=('A', 'T')), \
                patch('radar.utils.now_ist', return_value=SAT):
            fri = date(2026, 12, 18)                                    # the previous trading day on Saturday
            self.assertTrue(fp.refresh_async(self.db, self.user, D15, fri, slot='recent'))
            fp._RUNNING.clear()
            self.assertFalse(fp.refresh_async(self.db, self.user, D15, fri, slot='recent'))   # its own slot: throttled
            self.assertTrue(fp.refresh_async(self.db, self.user, D10, D16, slot='bulk'))      # the other slot: free
        self.assertEqual(len(started), 2)

    def test_the_background_run_reads_fyers_with_the_users_real_token_not_the_lock_token(self):
        # Final check, 2026-12-17: the cross-pod lock's token was assigned to the same name as the FYERS access token,
        # so every report call went out with a uuid (or '') and no report was ever read in production.
        started, got = [], []
        sess = Mock(); sess.get.return_value = self.user                # the job opens its own session
        self.enterContext(patch('server.db.SessionLocal', return_value=sess))
        with patch.object(fp.threading, 'Thread', side_effect=lambda **kw: started.append(kw) or Mock()), \
                patch('server.order_engine._live_creds', return_value=('APPID', 'REAL_FYERS_ACCESS_TOKEN')), \
                patch.object(fp, '_pod_lock', return_value='LOCK-UUID') as lock, \
                patch.object(fp, '_pod_unlock') as unlock, \
                patch.object(fp, 'refresh', side_effect=lambda s, u, app, tok, *a, **k: got.append((app, tok)) or 0), \
                patch('radar.utils.now_ist', return_value=SAT):
            self.assertTrue(fp.refresh_async(self.db, self.user, D15, date(2026, 12, 18), slot='recent'))
            started[0]['target']()                                      # run the background job inline
        self.assertEqual(got, [('APPID', 'REAL_FYERS_ACCESS_TOKEN')])
        lock.assert_called_once()
        self.assertEqual(unlock.call_args.args[1], 'LOCK-UUID')         # the lock is released with ITS token
        for bad in ('', None):                                          # and the same with no Valkey lock token
            got.clear(); started.clear(); fp._RUNNING.clear(); fp._LAST_RUN.clear()
            with patch.object(fp.threading, 'Thread', side_effect=lambda **kw: started.append(kw) or Mock()), \
                    patch('server.order_engine._live_creds', return_value=('APPID', 'REAL_FYERS_ACCESS_TOKEN')), \
                    patch.object(fp, '_pod_lock', return_value=bad), patch.object(fp, '_pod_unlock'), \
                    patch.object(fp, 'refresh', side_effect=lambda s, u, app, tok, *a, **k: got.append((app, tok)) or 0), \
                    patch('radar.utils.now_ist', return_value=SAT):
                ok = fp.refresh_async(self.db, self.user, D15, date(2026, 12, 18), slot='recent')
                if ok and started:
                    started[0]['target']()
            self.assertTrue(all(t == 'REAL_FYERS_ACCESS_TOKEN' for _, t in got), got)

    def test_the_page_reads_fyers_positions_itself_when_there_is_no_snapshot(self):
        # After the close nobody reads positions, so the Trades page showed "app trades only" (-6,371.65 on
        # 2026-12-17) although FYERS's own figure for the day (+996.30) was still available.
        started, calls = [], []
        fp._SNAP_AT.clear(); fp.PAGE_READS = True
        self.enterContext(patch('radar.utils.now_ist', return_value=THU.replace(hour=18, minute=0)))
        with patch.object(fp.threading, 'Thread', side_effect=lambda **kw: started.append(kw) or Mock()), \
                patch('server.order_engine._live_creds', return_value=('APPID', 'REAL_FYERS_ACCESS_TOKEN')), \
                patch('server.broker_orders.broker_pnl_snapshot', side_effect=lambda a, t, **k: calls.append((a, t)) or {}):
            self.assertTrue(fp.warm_snapshot_async(self.db, self.user))
            self.assertFalse(fp.warm_snapshot_async(self.db, self.user))      # throttled: one read per 10 minutes
            started[0]['target']()
        self.assertEqual(calls, [('APPID', 'REAL_FYERS_ACCESS_TOKEN')])
        self.assertEqual(len(started), 1)
        fp._SNAP_AT.clear()
        with patch('server.order_engine._live_creds', return_value=(None, None)):
            self.assertFalse(fp.warm_snapshot_async(self.db, self.user))      # not logged in: no read
        self.user.trading_mode = 'paper'; self.db.commit(); fp._SNAP_AT.clear()
        with patch('server.order_engine._live_creds', return_value=('APPID', 'T')):
            self.assertFalse(fp.warm_snapshot_async(self.db, self.user))      # paper users never read FYERS

    def test_the_page_read_may_run_at_any_time_of_day(self):
        # After midnight and before the open FYERS still lists the LAST session's positions - which is the session the
        # pages show then (session_day). What a read may stand for is decided by display_snapshot, not by the clock here.
        fp.PAGE_READS = True
        for when in (THU.replace(hour=0, minute=5), THU.replace(hour=8, minute=59), THU.replace(hour=9, minute=0),
                     THU.replace(hour=23, minute=55), SAT.replace(hour=12, minute=0)):
            fp._SNAP_AT.clear()
            with patch.object(fp.threading, 'Thread', side_effect=lambda **kw: Mock()), \
                    patch('server.order_engine._live_creds', return_value=('APPID', 'T')), \
                    patch('radar.utils.now_ist', return_value=when):
                self.assertTrue(fp.warm_snapshot_async(self.db, self.user), when)

    # ---- the current session: the last trading day until the next one opens ---------------------------------------------
    def test_session_day(self):
        at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=IST)
        cases = {'Thu 23:59': (at(17, 23, 59), 17), 'Fri 00:05': (at(18, 0, 5), 17), 'Fri 08:59': (at(18, 8, 59), 17),
                 'Fri 09:00': (at(18, 9, 0), 18), 'Fri 15:31': (at(18, 15, 31), 18), 'Sat 12:00': (at(19, 12, 0), 18),
                 'Sun 23:00': (at(20, 23, 0), 18), 'Mon 08:00': (at(21, 8, 0), 18), 'Mon 09:00': (at(21, 9, 0), 21)}
        for label, (now, day) in cases.items():
            self.assertEqual(fp.session_day(now), date(2026, 12, day), label)
        # a holiday: the session stays the last trading day, all day long
        holiday = date(2026, 12, 18)
        with patch('radar.utils.is_market_day', side_effect=lambda d=None: d.weekday() < 5 and d != holiday):
            self.assertEqual(fp.session_day(at(18, 11, 0)), date(2026, 12, 17))
            self.assertEqual(fp.session_day(at(21, 8, 0)), date(2026, 12, 17))       # Monday before the open
        self.assertTrue(fp.in_session_hours(at(18, 9, 0)))
        self.assertFalse(fp.in_session_hours(at(18, 15, 30)))
        self.assertFalse(fp.in_session_hours(at(18, 0, 15)))
        self.assertFalse(fp.in_session_hours(at(19, 11, 0)))

    SNAP17 = {'eq_realized': 996.3, 'eq_unrealized': 0.0, 'eq_total': 996.3,
              'eq_per_symbol': {'MARUTI': {'realized': 2211.0, 'unrealized': 0.0, 'net_qty': 0, 'ltp': 11000.0},
                                'POLICYBZR': {'realized': -1214.7, 'unrealized': 0.0, 'net_qty': 0, 'ltp': 1230.0}}}

    def snap(self, read_at, **over):
        """A positions snapshot read at an IST time."""
        from datetime import timezone
        return {**self.SNAP17, 'as_of': read_at.astimezone(timezone.utc).replace(tzinfo=None).isoformat(), **over}

    def test_an_emptied_positions_list_outside_session_hours_is_no_figure_but_a_true_zero_inside(self):
        at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=IST)
        empty = lambda t: self.snap(t, eq_realized=0.0, eq_total=0.0, eq_per_symbol={})
        self.assertIsNone(fp.display_snapshot(empty(at(18, 0, 14)), at(18, 0, 15)))        # FYERS cleared its positions
        self.assertIsNone(fp.display_snapshot(empty(at(17, 15, 40)), at(17, 15, 45)))      # after 15:30 too
        self.assertIsNotNone(fp.display_snapshot(empty(at(17, 11, 0)), at(17, 11, 1)))     # in the session: nothing traded yet
        self.assertIsNotNone(fp.display_snapshot(self.snap(at(18, 0, 14)), at(18, 0, 15)))
        self.assertIsNone(fp.display_snapshot(None, at(18, 0, 15)))

    def test_a_read_from_before_the_session_opened_is_not_that_sessions_figure(self):
        at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=IST)
        # read at 08:58 on Friday (Thursday's positions), shown at 09:02: Friday's session has opened
        self.assertIsNone(fp.display_snapshot(self.snap(at(18, 8, 58)), at(18, 9, 2)))
        self.assertIsNotNone(fp.display_snapshot(self.snap(at(18, 9, 1)), at(18, 9, 2)))
        self.assertIsNotNone(fp.display_snapshot(self.snap(at(17, 23, 50)), at(18, 0, 5)))   # read before midnight: same session

    def test_a_positions_figure_read_after_the_close_is_kept_as_a_provisional_row_for_the_session(self):
        at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=IST)
        now = at(18, 0, 15)
        self.assertTrue(fp.persist_session_snapshot(self.db, self.user, self.snap(at(18, 0, 14)), now))
        r = self.row(D17)
        self.assertEqual((r.gross, r.charges, r.net, r.final), (996.3, None, None, 0))
        self.assertEqual(r.notes, fp.POSITIONS_NOTE)
        self.assertEqual({x['symbol']: x['pnl'] for x in r.per_symbol}, {'MARUTI': 2211.0, 'POLICYBZR': -1214.7})
        self.assertFalse(fp.persist_session_snapshot(self.db, self.user, self.snap(at(18, 0, 16)), now))   # unchanged: no write
        t = fp.today_row(self.db, self.user, now)
        self.assertEqual((t['day'], t['gross'], t['source'], t['realized'], t['unrealized'], t['final']),
                         ('2026-12-17', 996.3, 'positions', 996.3, 0.0, False))
        self.assertIn(D17, fp.wanted(self.db, self.user, D17, D17, at(18, 8, 30)))   # the reports are still asked for
        # in session hours nothing is persisted (the engine's live figure is the figure), nor an emptied list
        self.assertFalse(fp.persist_session_snapshot(self.db, self.user, self.snap(at(18, 11, 0)), at(18, 11, 1)))
        self.assertFalse(fp.persist_session_snapshot(self.db, self.user, self.snap(at(18, 0, 20), eq_per_symbol={}), now))

    def test_a_provisional_positions_row_never_replaces_a_report_based_or_final_row(self):
        at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=IST)
        self.run_refresh(frm=D16, to=D16, now=THU)                                   # the 16th: from FYERS's reports, final
        self.assertFalse(fp.persist_session_snapshot(self.db, self.user, self.snap(at(17, 8, 0)), at(17, 8, 30)))
        self.assertEqual((self.row(D16).gross, self.row(D16).notes), (3195.5, None))
        self.fy.charges['2026-12-15'] = 99.0                                         # the 15th: report-based but provisional
        self.fy.realised['2026-12-15'] = ([{'symbol_name': 'NSE:X-EQ', 'realized_pnl': -100.0}], {'gross_pnl': -100.0})
        self.run_refresh(frm=D15, to=D15, now=at(16, 8, 30))
        self.assertEqual((self.row(D15).gross, self.row(D15).final), (-100.0, 0))
        with patch.object(fp, 'session_day', return_value=D15):
            self.assertFalse(fp.persist_session_snapshot(self.db, self.user, self.snap(at(16, 8, 0)), at(16, 8, 30)))
        self.assertEqual(self.row(D15).gross, -100.0)

    def test_fyers_reports_replace_the_provisional_positions_row_when_they_publish_the_day(self):
        at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=IST)
        with patch.object(fp, 'session_day', return_value=D16):
            fp.persist_session_snapshot(self.db, self.user, self.snap(at(17, 0, 14)), at(17, 0, 15))
        self.assertEqual((self.row(D16).gross, self.row(D16).notes), (996.3, fp.POSITIONS_NOTE))
        saved = dict(self.fy.realised), dict(self.fy.charges), dict(self.fy.trades)
        self.fy.realised.clear(); self.fy.charges.clear(); self.fy.trades.clear()    # 23:25: reports not published yet
        self.run_refresh(frm=D16, to=D16, now=at(17, 7, 0))
        r = self.row(D16)
        self.assertEqual((r.gross, r.notes, r.final), (996.3, fp.POSITIONS_NOTE, 0))  # the provisional figure stays
        self.fy.realised, self.fy.charges, self.fy.trades = saved                    # next morning: published
        self.later()
        self.run_refresh(frm=D16, to=D16, now=THU)
        r = self.row(D16)
        self.assertEqual((r.gross, r.charges, r.net, r.final, r.notes), (3195.5, 801.49, 2394.01, 1, None))
        self.assertEqual(fp.today_row(self.db, self.user, day=D16)['source'], 'report')

    def test_the_insights_view_puts_the_snapshot_on_the_session_day_not_on_a_new_calendar_day(self):
        at = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=IST)
        now = at(18, 0, 15)
        self.app_row(D17, -6371.65)
        v = fp.day_view(self.db, self.user, D10, date(2026, 12, 18), today_snapshot=self.snap(at(18, 0, 14)), now=now,
                        session=fp.session_day(now))
        self.assertEqual([(d['day'], d['source'], d['gross'], d['app_gross']) for d in v['days']],
                         [('2026-12-17', 'fyers_live', 996.3, -6371.65)])            # no row invented for the 18th
        # no snapshot any more, the provisional row stored: the session's figure, marked provisional
        fp.persist_session_snapshot(self.db, self.user, self.snap(at(18, 0, 14)), now)
        v = fp.day_view(self.db, self.user, D10, date(2026, 12, 18), now=now, session=fp.session_day(now))
        row = v['days'][0]
        self.assertEqual((row['day'], row['source'], row['gross'], row['final'], row.get('positions'), row['manual_kind']),
                         ('2026-12-17', 'fyers', 996.3, False, True, 'manual'))

    def test_a_failed_page_read_never_raises(self):
        started = []
        fp._SNAP_AT.clear(); fp.PAGE_READS = True
        self.enterContext(patch('radar.utils.now_ist', return_value=THU.replace(hour=18, minute=0)))
        with patch.object(fp.threading, 'Thread', side_effect=lambda **kw: started.append(kw) or Mock()), \
                patch('server.order_engine._live_creds', return_value=('APPID', 'T')), \
                patch('server.broker_orders.broker_pnl_snapshot', side_effect=RuntimeError('down')):
            self.assertTrue(fp.warm_snapshot_async(self.db, self.user))
            started[0]['target']()                                            # must swallow the error

    def test_a_provisional_row_is_not_asked_for_again_inside_the_recheck_window(self):
        self.fy.charges['2026-12-16'] = 750.0
        self.run_refresh(frm=D16, to=D16)
        self.assertNotIn(D16, fp.wanted(self.db, self.user, D16, D16, SAT))
        self.later()
        self.assertIn(D16, fp.wanted(self.db, self.user, D16, D16, SAT))

    def test_one_run_reads_a_bounded_number_of_days_and_nothing_older_than_90(self):
        self.fy.charges = {(D16 - timedelta(days=i)).isoformat(): 10.0 for i in range(120)}
        self.run_refresh(frm=date(2026, 1, 1))
        self.assertEqual(len([c for c in self.fy.calls if c[0] == 'realised']), fp.MAX_REPORT_DAYS_PER_RUN)
        self.assertGreaterEqual(min(c[1] for c in self.fy.calls if c[0] == 'charges'),
                                (SAT.date() - timedelta(days=fp.MAX_DAYS)).isoformat())

    def test_a_web_request_starts_at_most_one_refresh_per_user_in_the_window(self):
        started = []
        with patch.object(fp.threading, 'Thread', side_effect=lambda **kw: started.append(kw) or Mock()), \
                patch('server.order_engine._live_creds', return_value=('A', 'T')), \
                patch('radar.utils.now_ist', return_value=SAT):
            self.assertTrue(fp.refresh_async(self.db, self.user, D10, D16))
            fp._RUNNING.clear()                                         # that run has ended
            self.assertFalse(fp.refresh_async(self.db, self.user, D10, D16))
        self.assertEqual(len(started), 1)

    def test_the_cross_pod_lock_outlives_the_longest_run_and_is_released_at_the_end(self):
        worst = (2 + (fp.MAX_REPORT_DAYS_PER_RUN + 1) * 3) * (fp.CALL_GAP_SECONDS + bo._CALL_TIMEOUT)
        self.assertGreaterEqual(fp.LOCK_SECONDS, worst)
        vk = Mock(); vk.set.return_value = True
        runs = []
        with patch.object(fp.threading, 'Thread', side_effect=lambda **kw: runs.append(kw['target']) or Mock()), \
                patch.object(bo, '_valkey_client', return_value=vk), patch.object(fp, 'refresh', return_value=0), \
                patch('server.db.SessionLocal', return_value=Mock()), \
                patch('server.order_engine._live_creds', return_value=('A', 'T')), \
                patch('radar.utils.now_ist', return_value=SAT):
            self.assertTrue(fp.refresh_async(self.db, self.user, D10, D16))
            runs[0]()
        self.assertEqual(vk.set.call_args.kwargs['ex'], fp.LOCK_SECONDS)
        token = vk.set.call_args.args[1]
        self.assertEqual(vk.eval.call_args.args[1:], (1, f'fyers-pnl-run:{self.user.id}', token))   # compare-and-delete
        vk.delete.assert_not_called()

    def test_the_lock_is_released_only_if_it_is_still_ours(self):
        vk = Mock(); vk.eval.side_effect = RuntimeError('no scripting')          # the fallback: compare, then delete
        vk.get.return_value = b'someone-elses-token'
        with patch.object(bo, '_valkey_client', return_value=vk):
            fp._pod_unlock(self.user.id, 'our-token')
            vk.delete.assert_not_called()                                         # another pod's lock is left alone
            vk.get.return_value = b'our-token'
            fp._pod_unlock(self.user.id, 'our-token')
            vk.delete.assert_called_once()

    def test_the_cross_pod_lock_is_never_asked_for_while_holding_the_local_lock(self):
        held = []
        vk = Mock(); vk.set.side_effect = lambda *a, **k: held.append(fp._LOCK.locked()) or True
        with patch.object(fp.threading, 'Thread', return_value=Mock()), patch.object(bo, '_valkey_client', return_value=vk), \
                patch('server.order_engine._live_creds', return_value=('A', 'T')), \
                patch('radar.utils.now_ist', return_value=SAT):
            self.assertTrue(fp.refresh_async(self.db, self.user, D10, D16))
        self.assertEqual(held, [False])

    def test_another_pods_run_holds_the_lock(self):
        vk = Mock(); vk.set.return_value = None                        # SET NX refused: another pod is running
        with patch.object(fp.threading, 'Thread') as th, patch.object(bo, '_valkey_client', return_value=vk), \
                patch('server.order_engine._live_creds', return_value=('A', 'T')), \
                patch('radar.utils.now_ist', return_value=SAT):
            self.assertFalse(fp.refresh_async(self.db, self.user, D10, D16))
        th.assert_not_called()

    def test_paper_and_simulation_users_never_fetch(self):
        self.user.trading_mode = 'paper'
        with patch('server.order_engine._live_creds', return_value=('A', 'T')):
            self.assertFalse(fp.refresh_async(self.db, self.user, D10, D16))
        self.assertEqual(self.fy.calls, [])

    def test_a_failed_report_keeps_what_was_stored_and_marks_nothing_final(self):
        self.fy.realised_profit_history = Mock(return_value={'s': 'error', 'message': 'down'})
        self.assertEqual(self.run_refresh(frm=D15, to=D16), 0)
        self.assertEqual(fp.stored(self.db, self.user, D15, D16), {})

    def test_a_reply_that_is_not_a_dict_is_an_error_not_a_crash(self):
        self.fy.charges_history = Mock(return_value='<html>bad gateway</html>')
        with self.assertRaises(bo.OrderError):
            bo.fetch_charges_report('A', 'T', from_date='2026-12-16', to_date='2026-12-16')

    # ---- trade-history paging --------------------------------------------------------------------------------------
    def test_paging_reads_every_page_and_never_counts_a_fill_twice(self):
        self.fy.trades['2026-12-16'] = [fill('O', 'X', 1, 1, 1.0, i) for i in range(250)]
        r = bo.fetch_trade_history('A', 'T', from_date='2026-12-16', to_date='2026-12-16')
        self.assertEqual((len(r), r.truncated), (250, False))
        self.fy.ignore_page = True                                     # a broker that ignores page_no
        self.fy.calls.clear()
        r = bo.fetch_trade_history('A', 'T', from_date='2026-12-16', to_date='2026-12-16')
        self.assertEqual(len(r), 100)
        self.assertEqual(len(self.fy.calls), 2)                        # stops when a page adds nothing

    def test_a_short_page_is_not_taken_as_the_last_one(self):
        pages = {1: [fill('O', 'X', 1, 1, 1.0, i) for i in range(40)], 2: [fill('O', 'X', 1, 1, 1.0, 100 + i) for i in range(40)]}
        self.fy.tradehistory = lambda data: {'s': 'ok', 'data': pages.get(data.get('page_no', 1), [])}
        self.assertEqual(len(bo.fetch_trade_history('A', 'T', from_date='2026-12-16', to_date='2026-12-16')), 80)

    def test_several_charges_rows_for_one_day_are_added_up(self):
        ms = int(datetime(2026, 12, 16, tzinfo=IST).timestamp() * 1000)
        self.fy.charges_history = lambda data: {'s': 'ok', 'data': [
            {'trade_date': ms, 'total': 700.0, 'stt': 400.0}, {'trade_date': ms, 'total': 101.49, 'stt': 19.0}]}   # P8
        got = bo.fetch_charges_report('A', 'T', from_date='2026-12-16', to_date='2026-12-16')['2026-12-16']
        self.assertEqual((got['total'], got['stt']), (801.49, 419.0))

    def test_fills_of_different_orders_are_never_merged_even_with_the_same_trade_number(self):
        self.fy.trades['2026-12-16'] = [dict(fill(str(i), 'X', 1, 1, 1.0, 7)) for i in range(250)]
        self.assertEqual(len(bo.fetch_trade_history('A', 'T', from_date='2026-12-16', to_date='2026-12-16')), 250)

    def test_hitting_the_page_cap_is_reported_not_silent(self):
        self.fy.trades['2026-12-16'] = [fill('O', 'X', 1, 1, 1.0, i) for i in range(300)]
        r = bo.fetch_trade_history('A', 'T', from_date='2026-12-16', to_date='2026-12-16', max_pages=2)
        self.assertEqual((len(r), r.truncated), (200, True))

    # ---- the Insights view ------------------------------------------------------------------------------------------
    def test_groups_add_up_to_fyers_total_with_swing_and_hand_placed_as_their_own_groups(self):
        self.app_row(D16, 2500.0, source='auto')
        self.app_row(D16, -200.0, source='auto_smc', oid='APP2')
        self.run_refresh()
        v = fp.day_view(self.db, self.user, D10, D16, now=SAT)
        g = {x['group']: x['gross'] for x in v['groups']}
        self.assertEqual((g['ORB'], g['SMC'], g['Swing (delivery)'], g['Manual (FYERS)']), (2500.0, -200.0, 200.0, 695.5))
        self.assertAlmostEqual(sum(g.values()), v['total_gross'], places=2)
        self.assertEqual(v['total_gross'], 3195.5)
        self.assertEqual((v['charges_actual'], v['net_actual']), (801.49, 2394.01))

    def test_a_remainder_on_a_day_with_no_hand_placed_fill_is_called_a_difference(self):
        self.app_row(D16, 2990.0)
        self.fy.trades['2026-12-16'] = [t for t in self.fy.trades['2026-12-16'] if t['orderNumber'] != 'HAND9']
        self.run_refresh()
        v = fp.day_view(self.db, self.user, D10, D16, now=SAT)
        g = {x['group']: x['gross'] for x in v['groups']}
        self.assertEqual(g['Unexplained difference'], 5.5)
        self.assertEqual(g['Manual (FYERS)'], 0.0)
        self.assertAlmostEqual(sum(g.values()), v['total_gross'], places=2)

    def test_fo_rows_are_their_own_group_not_an_unexplained_difference(self):
        rows, sm = self.fy.realised['2026-12-16']                                   # P9
        rows = rows + [{'symbol_name': 'NSE:NIFTY26DEC25000CE', 'realized_pnl': -5000.0, 'segment_name': 'NSE_FO'}]
        self.fy.realised['2026-12-16'] = (rows, dict(sm, gross_pnl=-1804.5))
        self.app_row(D16, 2500.0)
        self.run_refresh()
        self.assertEqual((self.row(D16).fo_gross, self.row(D16).final), (-5000.0, 1))
        v = fp.day_view(self.db, self.user, D10, D16, now=SAT)
        g = {x['group']: x['gross'] for x in v['groups']}
        self.assertEqual((g['F&O'], g['Swing (delivery)'], g['Manual (FYERS)']), (-5000.0, 200.0, 495.5))
        self.assertAlmostEqual(sum(g.values()), v['total_gross'], places=2)

    def test_an_unknown_product_is_labelled_other_not_swing(self):
        self.fy.trades['2026-12-16'][2] = fill('HANDX', 'ITC', -1, 10, 400.0, 3, product='MARGIN')
        self.run_refresh()
        r = self.row(D16)
        self.assertEqual((r.swing_gross, r.other_gross), (0.0, 200.0))
        self.assertEqual([t['product'] for t in r.manual_trades if t['symbol'] == 'ITC'], ['Other (MARGIN)'])
        g = {x['group']: x['gross'] for x in fp.day_view(self.db, self.user, D10, D16, now=SAT)['groups']}
        self.assertEqual(g['Other products'], 200.0)

    def test_a_stock_traded_intraday_and_as_delivery_the_same_day_is_not_split_and_says_so(self):
        self.fy.trades['2026-12-16'].append(fill('HANDI', 'ITC', 1, 10, 380.0, 4))  # ITC intraday buy + CNC sell
        self.run_refresh()
        r = self.row(D16)
        self.assertEqual(r.swing_gross, 0.0)
        self.assertIn('ITC', r.notes)
        self.assertIn('ITC', [t['symbol'] for t in r.manual_trades])

    def test_an_adopted_fyers_row_is_the_apps_own_group_and_its_orders_are_not_hand_placed(self):
        o = self.app_row(D16, 2995.5, source='fyers', oid='HAND9')                  # adopted: its entry is HAND9
        o.exit_order_id = 'APP1'; self.db.commit()
        self.run_refresh()
        self.assertEqual(self.row(D16).manual_trades, [])
        g = {x['group']: x for x in fp.day_view(self.db, self.user, D10, D16, now=SAT)['groups']}
        self.assertEqual((g['FYERS (managed)']['gross'], g['FYERS (managed)']['trades']), (2995.5, 1))
        self.assertEqual(g['Swing (delivery)']['gross'], 200.0)
        self.assertNotIn('Unexplained difference', g)

    def test_days_with_nothing_on_them_are_not_shown(self):
        self.run_refresh()
        v = fp.day_view(self.db, self.user, D10, D16, now=SAT)
        self.assertEqual([r['day'] for r in v['days']], ['2026-12-16'])

    def test_today_is_the_positions_snapshot_while_there_is_one(self):
        snap = {'eq_realized': -1500.0, 'eq_unrealized': -192.0, 'as_of': '2026-12-17T05:30:00'}
        v = fp.day_view(self.db, self.user, D10, D17, today_snapshot=snap, open_gross=-100.0, now=THU)
        row = [r for r in v['days'] if r['day'] == '2026-12-17'][0]
        self.assertEqual((row['gross'], row['source'], row['final'], row['charges']), (-1692.0, 'fyers_live', False, None))
        self.assertAlmostEqual(sum(x['gross'] for x in v['groups']), -1692.0, places=2)

    # ---- the chart merge and the day endpoint -------------------------------------------------------------------------
    def test_the_chart_labels_each_bar_with_its_basis_and_keeps_the_app_figure_until_fyers_publishes(self):
        from server.routers.insights import _merge_daily
        app = [{'day': '2026-12-14', 'pnl': 90.0}, {'day': '2026-12-15', 'pnl': 40.0}, {'day': '2026-12-16', 'pnl': 10.0},
               {'day': '2026-12-17', 'pnl': 5.0}]
        days = [{'day': '2026-12-14', 'source': 'fyers', 'gross': 100.0, 'net': 80.0},
                {'day': '2026-12-15', 'source': 'fyers', 'gross': 50.0, 'net': None},
                {'day': '2026-12-16', 'source': 'app', 'gross': None, 'net': None, 'pending': True},
                {'day': '2026-12-17', 'source': 'fyers', 'gross': 7.0, 'net': 6.0}]
        got = _merge_daily(app, days, '2026-12-17', ended=False)
        self.assertEqual([(d['day'][-2:], d['pnl'], d['basis']) for d in got],
                         [('14', 80.0, 'fyers_net'), ('15', 50.0, 'fyers_gross'), ('16', 10.0, 'app'), ('17', 5.0, 'app')])
        self.assertEqual(_merge_daily(app, days, '2026-12-17', ended=True)[-1]['basis'], 'fyers_net')

    def test_the_day_endpoint_returns_the_signed_in_users_stored_day_only(self):
        from server.routers.insights import fyers_day, fyers_day_reread
        self.app_row(D16, 3000.0)
        self.run_refresh()
        got = fyers_day('2026-12-16', user=self.user, db=self.db)
        self.assertEqual((got['found'], got['gross'], got['charges'], got['net'], got['final'], got['swing_gross']),
                         (True, 3195.5, 801.49, 2394.01, True, 200.0))
        self.assertEqual([t['symbol'] for t in got['manual_trades']], ['CIPLA'])
        other = User(email='o@x', name='O', trading_mode='live', household_id=1)
        self.db.add(other); self.db.commit()
        self.assertEqual(fyers_day('2026-12-16', user=other, db=self.db), {'day': '2026-12-16', 'found': False})
        for bad in ('not-a-day', '2026-13-45', '', "2026-12-16' OR 1=1"):       # a malformed day never errors
            got = fyers_day(bad, user=self.user, db=self.db)
            self.assertEqual((got['found'], got.get('error')), (False, 'bad day'), bad)
        self.assertEqual(fyers_day_reread('2026-12-16', user=other, db=self.db), {'ok': False, 'reason': 'none', 'day': '2026-12-16'})
        self.assertEqual(fyers_day_reread('not-a-day', user=self.user, db=self.db)['ok'], False)
        self.assertEqual(self.row(D16).final, 1)                        # another user's request changed nothing

    def test_figures_are_per_user(self):
        self.run_refresh()
        other = User(email='o@x', name='O', trading_mode='live', household_id=1)
        self.db.add(other); self.db.commit()
        self.assertEqual(fp.stored(self.db, other, D10, D16), {})
        self.assertEqual(fp.day_view(self.db, other, D10, D16, now=SAT)['days'], [])


if __name__ == '__main__':
    unittest.main()
