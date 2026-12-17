"""One account, one capital (server/capital.py): live capital comes from FYERS once a day; swing is a share of
the account; intraday trades with the cash left; nothing is written in the middle of the engine's passes."""
import unittest
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server import broker_orders, capital, order_engine as oe
from server.models import AccountDay, Base, Household, Order, Settings, User

NOW = datetime(2026, 12, 16, 9, 20, tzinfo=IST)
CFG = {'capital_inr': 1000000}


class FakeFyers:
    def __init__(self, rows): self.rows, self.calls = rows, 0
    def funds(self):
        self.calls += 1
        return {'s': 'ok', 'fund_limit': self.rows}


def fyers_rows(cash_sod, total=None, clear=None, avail=None):
    """Rows as in the FYERS v3 funds docs sample (ids and titles verbatim)."""
    rows = [{'id': 1, 'title': 'Total Balance', 'equityAmount': total if total is not None else cash_sod, 'commodityAmount': 0},
            {'id': 3, 'title': 'Clear Balance', 'equityAmount': clear if clear is not None else cash_sod, 'commodityAmount': 0},
            {'id': 10, 'title': 'Available Balance', 'equityAmount': avail if avail is not None else cash_sod, 'commodityAmount': 0}]
    if cash_sod is not None:
        rows.append({'id': 9, 'title': 'Limit at start of the day', 'equityAmount': cash_sod, 'commodityAmount': 0})
    return rows


class OneAccountCapitalTest(unittest.TestCase):
    def setUp(self):
        capital._FAILED.clear()
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='t@example.test', name='T', trading_mode='live'); self.db.add(self.u)
        self.db.flush()
        self.db.add(Settings(user_id=self.u.id, data={'capital_inr': 1000000}))
        self.db.commit()
        self.fy = FakeFyers(fyers_rows(175000.0, total=180000.0, clear=170000.0, avail=150000.0))
        self.swing = (0.0, 0.0)                                   # (value at last close, cost)
        for p in (patch('radar.utils.now_ist', return_value=NOW),
                  patch.object(oe, '_live_creds', return_value=('APP', 'TOK')),
                  patch.object(capital, '_swing_book', side_effect=lambda db, u, mode: self.swing),
                  patch.object(broker_orders, '_model', return_value=self.fy),
                  patch.object(broker_orders, '_call', side_effect=lambda label, app, fn, **k: fn())):
            p.start(); self.addCleanup(p.stop)

    def prefs(self, **kw):
        self.db.query(Settings).filter_by(user_id=self.u.id).update({'data': {'capital_inr': 1000000, **kw}})
        self.db.commit()

    def morning(self):
        capital.refresh_all(self.db, CFG)

    # ---- live: the FYERS account is the capital ----
    def test_live_capital_is_the_fyers_cash_at_the_start_of_the_day_taken_once(self):
        self.morning(); self.morning()
        self.assertEqual(self.fy.calls, 1)
        self.assertEqual(oe._trading_capital(self.db, self.u, {}, CFG), 175000.0)   # the 10 lakh setting plays no part
        row = self.db.query(AccountDay).one()
        self.assertEqual((row.mode, row.source, row.cash_sod, row.total), ('live', 'limit at start of the day', 175000.0, 175000.0))

    def test_engine_passes_only_read(self):
        # Before the morning figure exists the engine places nothing - and reading never calls FYERS or writes.
        self.assertIsNone(oe._trading_capital(self.db, self.u, {}, CFG))
        self.assertEqual(self.fy.calls, 0)
        self.assertEqual(self.db.query(AccountDay).count(), 0)
        pending = Order(user_id=self.u.id, symbol='NSE:X-EQ', side='LONG', qty=1, entry=100.0, stop=99.0,
                        status='pending', source='auto', mode='paper')
        self.db.add(pending)                                      # an engine pass's unsaved work
        oe._trading_capital(self.db, self.u, {}, CFG)
        self.assertIn(pending, self.db.new)                       # untouched: not committed, not discarded

    def test_swing_share_splits_the_one_account(self):
        # FYERS cash 5 lakh at the start of the day, swing holdings worth 5 lakh, swing share 60%.
        self.fy.rows = fyers_rows(500000.0)
        self.swing = (500000.0, 450000.0)
        self.prefs(swing_exec_mode='semi', swing_share_pct=60)
        self.morning()
        s = capital.stored(self.db, self.u)
        self.assertEqual(s['total'], 1000000.0)                   # cash + swing holdings = the account
        self.assertEqual(s['swing_target'], 600000.0)
        self.assertEqual(s['swing_reserved'], 100000.0)           # cash kept for the swing buys still to make
        self.assertEqual(s['intraday'], 400000.0)                 # the rest of the cash
        self.assertEqual(oe._trading_capital(self.db, self.u, {}, CFG), 400000.0)

    def test_swing_off_means_all_cash_is_intraday(self):
        self.fy.rows = fyers_rows(500000.0)
        self.swing = (300000.0, 300000.0)
        self.prefs(swing_exec_mode='manual', swing_share_pct=60)  # a share is saved, but swing orders are off
        self.morning()
        self.assertEqual(capital.stored(self.db, self.u)['intraday'], 500000.0)

    def test_never_counts_collateral(self):
        # No start-of-day row: cash (Clear Balance), never Total Balance (= cash + pledged collateral).
        self.fy.rows = [r for r in fyers_rows(None, total=400000.0, clear=170000.0, avail=150000.0)]
        self.morning()
        self.assertEqual(capital.stored(self.db, self.u)['cash_sod'], 170000.0)

    def test_unreadable_fyers_no_new_trades_and_a_loss_limit_that_stays(self):
        with patch.object(oe, '_live_creds', return_value=(None, None)):
            self.morning()
            self.assertIsNone(oe._trading_capital(self.db, self.u, {}, CFG))
            self.assertEqual(oe._trading_capital(self.db, self.u, {}, CFG, for_loss_limit=True), 1000000.0)
        self.db.add(AccountDay(user_id=self.u.id, day='2026-12-15', mode='live', intraday=175000.0, total=175000.0))
        self.db.commit()
        with patch.object(oe, '_live_creds', return_value=(None, None)):
            self.assertEqual(oe._trading_capital(self.db, self.u, {}, CFG, for_loss_limit=True), 175000.0)

    def test_an_unfunded_account_gets_a_zero_figure_and_no_trades(self):
        self.fy.rows = fyers_rows(0.0, total=500000.0, clear=0.0, avail=500000.0)   # only pledged collateral
        for _ in range(5):
            self.morning()
        self.assertEqual(self.fy.calls, 1)                                         # taken once, no retries
        self.assertEqual(capital.stored(self.db, self.u)['intraday'], 0.0)        # collateral is not cash
        self.assertEqual(oe._trading_capital(self.db, self.u, {}, CFG), 0.0)

    def test_no_cash_row_at_all_is_retried_once_a_minute_never_using_collateral(self):
        self.fy.rows = [{'id': 1, 'title': 'Total Balance', 'equityAmount': 500000.0},
                        {'id': 10, 'title': 'Available Balance', 'equityAmount': 500000.0}]
        for _ in range(5):
            self.morning()
        self.assertEqual(self.fy.calls, 1)
        self.assertIsNone(oe._trading_capital(self.db, self.u, {}, CFG))           # no figure: no trades
        capital._FAILED[self.u.id] -= 61
        self.fy.rows = fyers_rows(175000.0)
        self.morning()
        self.assertEqual((self.fy.calls, capital.stored(self.db, self.u)['intraday']), (2, 175000.0))

    def test_paper_or_practice_profits_never_size_live_trades(self):
        from datetime import datetime as _dt
        self.morning()
        for mode, sim, pnl in (('paper', 0, 50000.0), ('paper', 1, 30000.0), ('live', 0, 5000.0)):
            self.db.add(Order(user_id=self.u.id, symbol='NSE:X-EQ', side='LONG', qty=1, entry=100.0, stop=99.0,
                              status='closed', source='auto', mode=mode, sim=sim, pnl=pnl,
                              closed_at=_dt(2026, 12, 16, 4, 0)))
        self.db.commit()
        self.assertEqual(oe._effective_capital(self.db, self.u, 175000.0, {}, CFG), 180000.0)   # live P&L only

    def test_booked_profit_grows_intraday_sizing(self):
        self.morning()
        with patch.object(oe, '_realized_today', return_value=20000.0):
            self.assertEqual(oe._effective_capital(self.db, self.u, 175000.0, {}, CFG), 195000.0)
        with patch.object(oe, '_realized_today', return_value=-20000.0):
            self.assertEqual(oe._effective_capital(self.db, self.u, 175000.0, {}, CFG), 155000.0)

    # ---- paper: the same model on the paper account ----
    def test_paper_account_uses_the_paper_capital_with_the_same_split(self):
        self.u.trading_mode = 'paper'; self.db.commit()
        self.assertEqual(oe._trading_capital(self.db, self.u, {}, CFG), 1000000.0)
        self.swing = (420000.0, 400000.0)                         # paper swing holdings bought for 4 lakh
        self.prefs(swing_exec_mode='auto', swing_share_pct=50)
        s = capital.snapshot(self.db, self.u, CFG)
        self.assertEqual((s['cash_sod'], s['total'], s['swing_target']), (600000.0, 1020000.0, 510000.0))
        self.assertEqual((s['swing_reserved'], s['intraday']), (90000.0, 510000.0))
        self.assertEqual(self.fy.calls, 0)                        # paper never calls the broker

    def test_swing_share_comes_only_from_the_users_own_settings(self):
        self.assertEqual(capital.swing_prefs(self.u), {'mode': 'manual', 'share_pct': 0.0, 'share_saved': False})
        self.prefs(swing_exec_mode='auto', swing_share_pct=250)
        self.assertEqual(capital.swing_prefs(self.u)['share_pct'], 100.0)


    def test_the_morning_figure_is_taken_only_on_market_days_from_nine_and_an_early_zero_is_not_kept(self):
        for when in (datetime(2026, 12, 16, 7, 30, tzinfo=IST),          # a practice sim ticking the engine early
                     datetime(2026, 12, 19, 10, 0, tzinfo=IST),          # Saturday
                     datetime(2026, 12, 16, 20, 0, tzinfo=IST),          # after the session
                     datetime(2026, 12, 25, 10, 0, tzinfo=IST)):         # Christmas, an NSE holiday
            with patch('radar.utils.now_ist', return_value=when):
                self.morning()
        self.assertEqual((self.fy.calls, self.db.query(AccountDay).count()), (0, 0))
        self.fy.rows = fyers_rows(0.0)                                      # 09:05: FYERS shows 0 so far
        with patch('radar.utils.now_ist', return_value=datetime(2026, 12, 16, 9, 5, tzinfo=IST)):
            self.morning()
        self.assertEqual(self.db.query(AccountDay).count(), 0)              # not kept: asked again later
        capital._FAILED.clear()
        self.fy.rows = fyers_rows(175000.0)
        self.morning()                                                      # 09:20
        self.assertEqual(capital.stored(self.db, self.u)['intraday'], 175000.0)


    def test_the_daily_loss_limit_never_switches_off_at_a_zero_slice(self):
        self.db.add(AccountDay(user_id=self.u.id, day='2026-12-15', mode='live', intraday=175000.0, total=175000.0))
        self.db.commit()
        self.fy.rows = fyers_rows(0.0)                       # today: no cash (collateral only)
        self.morning()
        self.assertEqual(oe._trading_capital(self.db, self.u, {}, CFG), 0.0)                  # no new trades
        self.assertEqual(oe._trading_capital(self.db, self.u, {}, CFG, for_loss_limit=True), 175000.0)
        blocked, why, flatten = oe._account_decision(
            halted=False, day_pnl=-50000.0, capital=oe._trading_capital(self.db, self.u, {}, CFG, for_loss_limit=True),
            loss_pct=3.0, open_count=1, max_concurrent=5, opened_today=1, max_trades=30, recent_pnls=[], pause_after=0)
        self.assertTrue(blocked and flatten)                  # still flattens a losing day

    def test_an_unreadable_swing_ledger_gives_no_figure_not_an_empty_one(self):
        with patch.object(capital, '_swing_book', return_value=None):
            self.morning()
            self.assertIsNone(oe._trading_capital(self.db, self.u, {}, CFG))
            self.assertEqual(self.db.query(AccountDay).count(), 0)


if __name__ == '__main__':
    unittest.main()
