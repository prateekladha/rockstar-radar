"""Final review A (money path, 2026-12-19) - the combination bugs, failing first.

P1  A resting ORB limit (unfilled, it can rest for hours) made `_manual_positions` treat the stock as "entry in flight"
    and hide a HAND position opened in FYERS in that stock: no one-book stop, not counted as a position, and the limit
    stayed working ("never enter a stock held by hand"). Now an ORB limit the latest order-book read showed UNFILLED
    is not in flight; when a hand position appears beside it, the limit is cancelled first and the hand
    position is adopted (protected) once the row has followed the book. A partly filled limit is still in flight.
"""
import json
import time
from datetime import datetime, timedelta
from unittest.mock import patch

from server import broker_orders as bo
from server import order_engine as oe
from server.models import Order
from tests.test_one_book import BUY, SELL, X, OneBookTest


class HandPositionBesideARestingOrbLimit(OneBookTest):
    def setUp(self):
        super().setUp()
        for d in (oe._ORB_UNFILLED_SEEN, oe._ORB_LIMIT_CANCEL_SENT, oe._ORB_UNREADABLE_SINCE):
            d.clear()
        oe._ORB_CANCEL_TIMES.clear()

    def resting_limit(self, side='LONG', entry=99.0, qty=10):
        o = oe._place_auto_order(self.db, self.user, symbol='X', side=side, qty=qty, entry=entry,
                                 stop=entry - 1 if side == 'LONG' else entry + 1, target=None, order_type='limit',
                                 source='auto', margin_used=0.0, note='Auto trade', sdata={}, cfg={},
                                 app_id='A', token='T', exec_mode='auto')
        self.db.commit()
        self.sync()
        r = self.row(o)
        self.assertEqual((r.status, r.order_type), ('pending', 'limit'))
        return r

    def test_same_direction_hand_position_cancels_the_limit_and_is_adopted_with_a_stop(self):
        lim = self.resting_limit('LONG')
        self.fy.manual(X, BUY, 50, 100.0)
        self.passes(4)
        self.assertEqual(self.row(lim).status, 'cancelled')                 # the limit no longer works at FYERS
        self.assertFalse([w for w in self.fy.working() if w['id'] == lim.broker_order_id])
        [r] = self.fyers_rows('X')
        self.assertEqual((r.side, r.qty, r.status), ('LONG', 50, 'open'))
        self.passes(1)
        self.assertTrue(self.fy.by_tag(f'rr{r.id}s'))                       # protected by a stop
        self.assertEqual(self.fy.net(X), 50)                                # nothing traded by the platform

    def test_opposite_direction_hand_position_is_protected_too(self):
        lim = self.resting_limit('LONG')
        self.fy.manual(X, SELL, 40, 100.0)
        self.passes(4)
        self.assertEqual(self.row(lim).status, 'cancelled')
        [r] = self.fyers_rows('X')
        self.assertEqual((r.side, r.qty), ('SHORT', 40))
        self.passes(1)
        self.assertTrue(self.fy.by_tag(f'rr{r.id}s'))
        self.assertEqual(self.fy.net(X), -40)

    def test_the_hand_position_counts_as_a_position_beside_the_limit(self):
        self.resting_limit('LONG')
        self.fy.manual(X, BUY, 50, 100.0)
        self.sync()                                                         # book read after this positions read
        bo._PNL_CACHE.clear()
        self.assertEqual(oe._manual_positions(self.db, self.user), {'X': 50})

    def test_a_limit_the_latest_book_read_did_not_show_unfilled_still_hides_the_stock(self):
        lim = self.resting_limit('LONG')
        self.fy.manual(X, BUY, 50, 100.0)
        oe._ORB_UNFILLED_SEEN.pop(lim.id, None)                             # e.g. the web pod: no book read of its own
        snap = {'eq_net': {'X': 50}, 'ts': time.time()}
        self.assertEqual(oe._manual_positions(self.db, self.user, snap), {})

    def test_a_partly_filled_limit_is_still_in_flight_and_the_hand_shares_are_never_mixed_with_its_fill(self):
        lim = self.resting_limit('LONG', qty=10)
        self.fy.fill(lim.broker_order_id, 99.0, qty=4)
        self.fy.manual(X, BUY, 50, 100.0)
        self.sync()
        self.assertEqual(self.fyers_rows('X'), [])                          # in flight: nothing adopted on this read
        self.assertNotIn(lim.id, oe._ORB_UNFILLED_SEEN)
        self.passes(2)                                                      # (the partial-entry rule settles the row)
        r = self.row(lim)
        self.assertEqual((r.status, r.qty), ('open', 4))                    # the platform's own 4 shares
        self.age_rows()
        self.passes(3)                                                      # then the one-book rules take the hand 50
        managed = sum(o.qty for o in self.rows(status='open') if oe.watchpins.bare(o.symbol) == 'X')
        self.assertEqual((managed, self.fy.net(X)), (54, 54))               # every share managed, none counted twice
        self.assertFalse(any('orb_limit_hand_position' in str(c) for c in self.alerts.call_args_list))


# ---------------------------------------------------------------------------------------------- P2 lease fence
from tests import test_auto_verdicts as _AV                       # noqa: E402  (module, so its tests are not re-run)


class EntryPassesStopWhenTheLeaseIsLost(_AV.unittest.TestCase):
    """P2: the lease can be lost in the middle of an entry pass. No new entry may be sent after that."""
    setUp = _AV.AutoVerdictTest.setUp
    orders = _AV.AutoVerdictTest.orders

    def tearDown(self):
        oe._LEASE_LOST.clear()

    def _lose_after_first(self):
        real = oe._place_auto_order

        def place(*a, **k):
            r = real(*a, **k)
            oe._LEASE_LOST.set()                 # the heartbeat reports the lease lost right after the first send
            return r
        return patch.object(oe, '_place_auto_order', side_effect=place)

    def test_orb_pass(self):
        self.rows = [_AV.row(f'S{i}', 900 - i) for i in range(3)]
        with self._lose_after_first(), patch.dict(_AV.CFG, orb_auto_top_n=0):
            made = oe._auto_trade(self.db)
        self.assertEqual((made, len(self.orders())), (1, 1))

    def test_smc_pass(self):
        plan = {'side': 'LONG', 'entry': 100.0, 'stop': 98.0, 'target': 106.0, 'rr': 2.9, 'confluence': True,
                'in_fresh_ob': True, 'vwap_pct': 0.3, 'ob_touches': 0}   # passes rule D
        brk = {'type': 'CHOCH', 'bias': 'BULLISH', 'level': 99.0, 'time': '2026-12-15T10:05:00+05:30', 'internal': True}
        self.opps = [{'symbol': f'NSE:T{i}-EQ', 'score': 90, 'trade': dict(plan), 'turnover_cr': 500,
                      'price_time': _AV.NOW.isoformat(), 'structure_break': brk} for i in range(3)]
        with self._lose_after_first(), patch.object(oe, '_exec_mode', return_value='auto'), \
                patch.object(oe, '_before_smc_settle', return_value=False), patch.object(oe, '_price_map', return_value={}):
            made = oe._auto_trade_smc(self.db)
        self.assertEqual((made, len(self.orders())), (1, 1))

    def test_the_other_loops_stop_at_the_next_user_or_row(self):
        from server.models import Order as O
        for i in range(2):
            self.db.add(O(user_id=self.u.id, symbol=f'NSE:A{i}-EQ', side='LONG', qty=1, entry=100, stop=99,
                          status='awaiting', source='auto', mode='paper'))
        self.db.commit()
        oe._LEASE_LOST.set()
        self.assertEqual(oe._expire_awaiting(self.db), 0)
        with patch('radar.utils.now_ist', return_value=_AV.NOW.replace(hour=15, minute=25)):
            self.assertEqual(oe._square_off_paper(self.db), 0)
            self.assertEqual(oe._square_off_live(self.db), 0)
        self.db.expire_all()
        self.assertEqual({o.status for o in self.db.query(O).all()}, {'awaiting'})


# ---------------------------------------------------------------------------------------------- P3 Confirm wins
from tests import test_orb_true_retest as _TR                      # noqa: E402


class AConfirmedTicketIsNeverReplaced(_AV.unittest.TestCase):
    """P3: replace-don't-stack replaced a semi ticket the owner had CONFIRMED (a working order) on the next re-price:
    the confirmed order was cancelled (live: at FYERS) and a fresh 'awaiting' ticket appeared. The owner's Confirm wins."""
    setUp = _TR.OrderEngineDb.setUp
    ROW = _TR.OrderEngineRound2.ROW
    _place = _TR.OrderEngineRound2._place

    def _confirm(self):
        import asyncio
        from server.routers import trading
        with patch.object(oe, '_exec_mode', return_value='semi'):
            self._place(stop=99.4)
        old = self.db.query(Order).one()
        asyncio.run(trading.confirm_order(old.id, user=self.u, db=self.db))
        self.db.expire_all()
        self.assertEqual(old.status, 'pending')
        return old

    def test_paper(self):
        old = self._confirm()
        with patch.object(oe, '_exec_mode', return_value='semi'):
            self._place(stop=99.2)                                    # the next pass: the stop moved a little
        self.db.expire_all()
        self.assertEqual([(o.id, o.status) for o in self.db.query(Order).all()], [(old.id, 'pending')])

    def test_live_working_order_is_not_cancelled_at_the_broker(self):
        old = self._confirm()
        old.mode = 'live'; old.broker_order_id = 'B1'; self.db.commit()
        with patch.object(oe, '_exec_mode', return_value='semi'), patch.object(oe, '_book', return_value=('live', 0)), \
                patch.object(oe, '_cancel_orb_limit_live') as c:
            self._place(stop=99.2)
        c.assert_not_called()

    def test_the_mark_is_set_by_the_claim_itself_and_survives_a_long_note(self):
        with patch.object(oe, '_exec_mode', return_value='semi'):
            self._place(stop=99.4)
        old = self.db.query(Order).one()
        old.note = 'x' * 300 + ' ' + oe._orb_sig_tag(100.5, 99.4); old.note = old.note[-255:]; self.db.commit()
        self.assertIsNotNone(oe._orb_replaceable(old, 'LONG', 100.5, 99.2))   # unconfirmed: may be replaced
        import asyncio
        from server.routers import trading
        asyncio.run(trading.confirm_order(old.id, user=self.u, db=self.db))
        self.db.expire_all()
        self.assertIsNone(oe._orb_replaceable(old, 'LONG', 100.5, 99.2))


# ---------------------------------------------------------------------------------------------- O1 SMC sizing
class SmcSizedFromThePriceActuallyUsed(_AV.unittest.TestCase):
    """O1: the SMC entry goes at MARKET and its R:R is re-checked at the live price, but it was SIZED from the plan's
    entry: with the price 1 away from a 2-wide stop, the real risk was 1.5x the per-trade limit."""
    setUp = _AV.AutoVerdictTest.setUp

    def test_auto_entry_risk_at_the_live_price_is_within_the_limit(self):
        plan = {'side': 'LONG', 'entry': 100.0, 'stop': 98.0, 'target': 112.0, 'rr': 2.9, 'confluence': True,
                'in_fresh_ob': True, 'vwap_pct': 0.3, 'ob_touches': 0}   # passes rule D
        brk = {'type': 'CHOCH', 'bias': 'BULLISH', 'level': 99.0, 'time': '2026-12-15T10:05:00+05:30', 'internal': True}
        self.opps = [{'symbol': 'NSE:T0-EQ', 'score': 90, 'trade': plan, 'turnover_cr': 5000,
                      'price_time': _AV.NOW.isoformat(), 'structure_break': brk}]
        with patch.object(oe, '_exec_mode', return_value='auto'), patch.object(oe, '_before_smc_settle', return_value=False), \
                patch.object(oe, '_price_map', return_value={'T0': 101.0}):
            self.assertEqual(oe._auto_trade_smc(self.db), 1)
        o = self.db.query(Order).one()
        limit = 500000 * float(_AV.CFG.get('smc_risk_pct', 0.5)) / 100
        self.assertLessEqual(o.qty * (101.0 - 98.0), limit + 1e-6)
        self.assertGreater(o.qty * (101.0 - 98.0), limit * 0.9)            # sized to the limit, not far under it


class SmcConfirmRiskAtTheLivePrice(_AV.unittest.TestCase):
    def test_an_untouched_live_smc_ticket_is_measured_at_the_live_price(self):
        from types import SimpleNamespace
        from server.routers import trading
        o = SimpleNamespace(note='Auto SMC', stop=98.0, entry=100.0, qty=1250, order_type='market', source='auto_smc',
                            symbol='NSE:T0-EQ', side='LONG', mode='live')
        with patch.object(oe, '_price_map', return_value={'T0': 101.0}), \
                patch.object(trading, '_risk_limit', return_value=(2500.0, 0.5, None)):
            r = trading._confirm_risk_error(None, SimpleNamespace(), o)
        self.assertIsNotNone(r)
        self.assertEqual(r.status_code, 400)
        o.qty = 800
        with patch.object(oe, '_price_map', return_value={'T0': 101.0}), \
                patch.object(trading, '_risk_limit', return_value=(2500.0, 0.5, None)):
            self.assertIsNone(trading._confirm_risk_error(None, SimpleNamespace(), o))


# ---------------------------------------------------------------------------------------------- O2 midday window
class MiddayNoEntryWindow(_AV.unittest.TestCase):
    """O2: the owner's ORB no-entry window ("no NEW ORB trade is opened in it", orb_no_entry_start/end) held only the
    engine's new tickets: a limit resting from 11:50 could fill at 12:10, and Confirm did not look at the window."""
    setUp_db = _TR.OrderEngineDb.setUp
    ROW = _TR.OrderEngineRound2.ROW

    def setUp(self):
        self.setUp_db()
        self.cfg = dict(_TR.OCFG, orb_no_entry_start='12:00', orb_no_entry_end='13:00')
        p = patch('radar.utils.load_config', return_value=self.cfg)
        p.start(); self.addCleanup(p.stop)

    def _row(self, status='pending', mode='paper', bid=None):
        o = Order(user_id=self.u.id, symbol='NSE:AAA-EQ', side='LONG', qty=10, entry=100.5, stop=99.4, status=status,
                  mode=mode, sim=0, source='auto', order_type='limit', broker_order_id=bid,
                  created_at=datetime(2026, 12, 15, 4, 0))
        self.db.add(o); self.db.commit()
        return o

    def test_a_resting_paper_limit_is_cancelled_when_the_window_starts(self):
        o = self._row()
        self.now = _TR.NOW.replace(hour=11, minute=59)
        self.assertEqual(oe._expire_orb_limits(self.db, self.cfg), 0)
        self.now = _TR.NOW.replace(hour=12, minute=0)
        self.assertEqual(oe._expire_orb_limits(self.db, self.cfg), 1)
        self.db.expire_all()
        self.assertEqual(o.status, 'cancelled')
        self.assertIn('no-entry window', o.note)

    def test_a_resting_live_limit_is_cancelled_at_the_broker(self):
        self._row(mode='live', bid='B1')
        self.now = _TR.NOW.replace(hour=12, minute=10)
        with patch.object(oe, '_live_creds', return_value=('A', 'T')), patch.object(oe, '_cancel_live_entry') as c:
            self.assertEqual(oe._expire_orb_limits(self.db, self.cfg), 1)
        c.assert_called_once()

    def test_no_window_configured_changes_nothing(self):
        o = self._row()
        self.now = _TR.NOW.replace(hour=12, minute=10)
        self.assertEqual(oe._expire_orb_limits(self.db, dict(self.cfg, orb_no_entry_start='')), 0)
        self.assertEqual(o.status, 'pending')

    def test_confirm_inside_the_window_is_refused(self):
        import asyncio
        from server.routers import trading
        o = self._row(status='awaiting')
        self.rows = [dict(self.ROW)]
        self.now = _TR.NOW.replace(hour=12, minute=30)
        r = asyncio.run(trading.confirm_order(o.id, user=self.u, db=self.db))
        self.assertEqual(r.status_code, 409)
        self.assertIn('no-entry window', r.body.decode())
        self.db.expire_all()
        self.assertEqual(o.status, 'awaiting')                     # refused, not cancelled: confirmable after 13:00


# ---------------------------------------------------------------------------------------------- O3 square-off isolation
class SquareOffStepsAreIsolated(_AV.unittest.TestCase):
    """O3: `_square_off_paper(db) + _square_off_live(db) + _square_off_sim(db)` at the end of tick(): an exception in
    the paper (or sim) step skipped the LIVE square-off. Each step runs on its own; a failure is logged and alerted."""
    setUp = _AV.AutoVerdictTest.setUp

    def _tick(self, with_rows):
        calls = []
        oe._SQ_STEP_ALERT_AT.clear()
        if with_rows:
            self.db.add(Order(user_id=self.u.id, symbol='NSE:A-EQ', side='LONG', qty=1, entry=100, stop=99,
                              status='open', source='auto', mode='paper'))
            self.db.commit()

        def boom(db):
            calls.append('paper')
            raise RuntimeError('paper square-off broke')
        with patch.object(oe, '_square_off_paper', side_effect=boom), \
                patch.object(oe, '_square_off_live', side_effect=lambda db: calls.append('live') or 0), \
                patch.object(oe, '_square_off_sim', side_effect=lambda db: calls.append('sim') or 0), \
                patch.object(oe, '_auto_trade', return_value=0), patch.object(oe, '_auto_trade_smc', return_value=0), \
                patch.object(oe, '_loss_guard', return_value=0), patch.object(oe, '_book_only_passes'), \
                patch.object(oe, '_withdraw_orb_limits', return_value=0), \
                patch.object(oe, '_send_owner_alert') as support:
            oe.tick(self.db, True)
        return calls, support

    def test_live_square_off_runs_after_a_paper_failure_with_nothing_open(self):
        calls, support = self._tick(False)
        self.assertEqual(calls, ['paper', 'live', 'sim'])
        support.assert_called_once()                                        # the failure is told, not swallowed
        self.assertIn('paper', support.call_args[0][0])

    def test_live_square_off_runs_after_a_paper_failure_with_open_rows(self):
        calls, _ = self._tick(True)
        self.assertIn('live', calls)
        self.assertIn('sim', calls)
