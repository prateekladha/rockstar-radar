"""Regression tests for the ENTRIES audit of 2026-12-18 (how a signal becomes an order).

Each class is one finding of the audit register (E-A1 ... E-C); every test states the CORRECT behaviour and
failed before the fix. E-A3 (paper waits for the entry price, live sends a market order), E-A4 (which entry
rules Confirm re-applies) and E-B4 (margin gate off writes a live user's order as paper) need the owner's
decision and are deliberately not covered here."""
import asyncio
import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.control import ControlError, USER_EDITABLE, check_trading_times, validate_config_patch
from radar.utils import IST
from server import order_engine as oe
from server.models import AutoVerdict, Base, Household, Order, Settings, User

REAL_PARITY_CTX = oe._parity_ctx
ROOT = os.path.join(os.path.dirname(__file__), '..')
NOW = datetime(2026, 12, 15, 10, 30, tzinfo=IST)
UTCNOW = NOW.astimezone(timezone.utc).replace(tzinfo=None)
with open(os.path.join(ROOT, 'config.json'), encoding='utf-8') as _f:
    SHIPPED = json.load(_f)
# The ORB no-entry window (shipped 10:30-15:30, owner 2026-12-23) is switched off here so each test sees the ONE rule it
# is about; the shipped window itself is tested in ShippedOrbWindowTest.
CFG = dict(SHIPPED, paper_margin_gate=False, orb_no_entry_start='', orb_no_entry_end='')


def row(sym, turnover=900, state='RETEST_READY', side='LONG', age=20, entry=100.0, stop=98.0, **kw):
    return {'symbol': f'NSE:{sym}-EQ', 'state': state, 'side': side, 'entry': entry, 'stop': stop, 'target': 106.0,
            'price': entry, 'turnover_cr': turnover, 'signal_age_sec': age, 'source': 'AUTO', 'provisional': False, **kw}


def opp(sym, side='LONG', entry=100.0, stop=98.0, target=106.0):
    return {'symbol': f'NSE:{sym}-EQ', 'score': 90, 'price_time': NOW.isoformat(),   # the tick it was priced on
            'trade': {'side': side, 'entry': entry, 'stop': stop, 'target': target, 'rr': 2.5, 'confluence': True,
                      'vwap_pct': 0.3, 'ob_touches': 0},   # passes rule D
            'structure_break': {'type': 'BOS', 'bias': 'BULLISH' if side == 'LONG' else 'BEARISH', 'level': 99.0,
                                'time': '2026-12-15T10:05:00+05:30', 'internal': False}}


class EntriesCase(unittest.TestCase):
    MODE = 'paper'
    SETTINGS = {'capital_inr': 500000, 'risk_pct': 1.0}
    CFG_EXTRA: dict = {}
    PARITY = (None, None, 0.0, set())      # what _parity_ctx returns (None = broker login unreadable)

    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='t@example.test', name='T', trading_mode=self.MODE, auto_paper_trade=1)
        self.db.add(self.u); self.db.flush()
        self.db.add(Settings(user_id=self.u.id, data=dict(self.SETTINGS)))
        self.db.commit()
        oe._VERDICTS_SAVED.clear(); oe._VERDICTS_LOADED['day'] = None
        oe._SKIPPED_OLD.update(day=None, seen=set()); oe._ENTRY_COOLDOWN.clear()
        getattr(oe, '_SMC_ACCOUNT_VERDICTS', {}).clear()
        self.rows, self.opps = [], []
        self.cfg = dict(CFG, **self.CFG_EXTRA)
        self.now = NOW
        ps = [patch('radar.utils.now_ist', side_effect=lambda: self.now),
              patch('radar.utils.load_config', side_effect=lambda *a, **k: self.cfg),
              patch.object(oe.scanners, 'radar_state', side_effect=lambda db, u: {'data_mode': 'live', 'all': self.rows}),
              patch.object(oe.scanners, 'smc_state', side_effect=lambda db, u: {'opportunities': self.opps}),
              patch.object(oe, '_parity_ctx', side_effect=lambda db, u, cfg: self.PARITY)]
        for p in ps:
            p.start(); self.addCleanup(p.stop)

    def set(self, **kw):
        s = self.u.settings; s.data = dict(s.data, **kw); self.db.add(s); self.db.commit()

    def mk(self, sym, status, side='LONG', source='auto', mode='paper', sim=0, **kw):
        o = Order(user_id=self.u.id, symbol=sym, side=side, qty=10, entry=100, stop=98, status=status, source=source,
                  mode=mode, sim=sim, created_at=UTCNOW, **kw)
        self.db.add(o); self.db.commit()
        return o

    def held(self, sym, side='LONG', source='auto', **kw):
        return self.mk(sym, 'open', side=side, source=source, fill_price=100.0, filled_at=UTCNOW, **kw)

    def verdicts(self, strategy='orb'):
        self.db.expire_all()
        return {v.symbol: (v.code, v.reason) for v in self.db.query(AutoVerdict).filter_by(strategy=strategy).all()}

    def orders(self, sym):
        self.db.expire_all()
        return [(o.source, o.side, o.status) for o in self.db.query(Order).filter_by(symbol=sym).all()]

    def sd(self):
        return oe.user_settings(self.u.settings.data)


# ---------------------------------------------------------------------------------------------------------
class EA1_ReversalExitRunsWhenNewEntriesAreBlocked(EntriesCase):
    """An open ORB position is exited on the opposite signal whatever stops NEW entries."""

    def reversal(self):
        pos = self.held('AAA', side='LONG')
        self.rows = [row('AAA', side='SHORT', entry=99.0, stop=101.0), row('BBB')]     # BBB: a fresh, enterable signal
        oe._auto_trade(self.db)
        self.db.refresh(pos)
        return pos

    def assert_exited_and_nothing_new(self, pos):
        self.assertEqual((pos.status, pos.exit_reason), ('closed', 'reversal'))
        self.assertEqual(self.orders('BBB'), [])                       # no new entry slipped through
        self.assertEqual(self.orders('AAA'), [('auto', 'LONG', 'closed')])   # ...and no entry on the reversal side

    def test_full_book(self):
        self.set(max_concurrent_positions=1)
        self.assert_exited_and_nothing_new(self.reversal())
        self.assertEqual(self.verdicts()['BBB'][0], 'account')

    def test_stop_trading(self):
        self.set(trading_halted=True)
        self.assert_exited_and_nothing_new(self.reversal())

    def test_max_trades_per_day(self):
        self.cfg['max_trades_per_day'] = 1
        self.assert_exited_and_nothing_new(self.reversal())

    def test_three_losers_in_a_row(self):
        for s in ('X1', 'X2', 'X3'):
            self.mk(s, 'closed', pnl=-100.0, result_r=-0.5, closed_at=UTCNOW)
        self.assert_exited_and_nothing_new(self.reversal())

    def test_broker_login_unreadable(self):
        self.PARITY = None
        self.assert_exited_and_nothing_new(self.reversal())
        self.assertEqual(self.verdicts()['BBB'][0], 'no_broker')

    def test_orb_set_to_manual_with_an_auto_position_open(self):
        self.set(orb_exec_mode='manual')
        self.assert_exited_and_nothing_new(self.reversal())
        self.assertEqual(self.verdicts()['BBB'][0], 'manual')

    def test_live_position_is_exited_at_the_broker_when_the_gate_blocks(self):
        self.u.trading_mode = 'live'; self.db.commit()          # a live account: its live row is the book traded
        self.set(trading_halted=True)
        pos = self.held('AAA', side='LONG', mode='live')
        self.rows = [row('AAA', side='SHORT', entry=99.0, stop=101.0)]
        with patch.object(oe, '_live_creds', return_value=('app', 'tok')), \
                patch.object(oe, '_exit_live', return_value=True) as ex:
            oe._auto_trade(self.db)
        self.assertEqual(ex.call_count, 1)
        self.assertEqual((ex.call_args[0][2:4], ex.call_args[0][4].id, ex.call_args[0][5]),
                         (('app', 'tok'), pos.id, 'reversal'))

    def test_same_side_signal_is_no_exit(self):
        self.set(trading_halted=True)
        pos = self.held('AAA', side='LONG')
        self.rows = [row('AAA', side='LONG')]
        oe._auto_trade(self.db)
        self.db.refresh(pos)
        self.assertEqual(pos.status, 'open')

    def test_room_in_book_exits_once_and_does_not_enter_the_other_side_in_the_same_pass(self):
        self.assert_exited_and_nothing_new_side(self.reversal_only())

    def reversal_only(self):
        pos = self.held('AAA', side='LONG')
        self.rows = [row('AAA', side='SHORT', entry=99.0, stop=101.0)]
        oe._auto_trade(self.db)
        self.db.refresh(pos)
        return pos

    def assert_exited_and_nothing_new_side(self, pos):
        self.assertEqual((pos.status, pos.exit_reason), ('closed', 'reversal'))
        self.assertEqual(self.orders('AAA'), [('auto', 'LONG', 'closed')])


# ---------------------------------------------------------------------------------------------------------
class EA2_OnePositionPerStockOnTheOrbSide(EntriesCase):
    """ORB never opens a stock the user already holds (or has an order waiting in), whoever opened it."""

    def assert_not_entered(self, code='in_position'):
        self.rows = [row('AAA', side='SHORT', entry=99.0, stop=101.0)]
        oe._auto_trade(self.db)
        self.assertEqual([x for x in self.orders('AAA') if x[0] == 'auto'], [])
        self.assertEqual(self.verdicts()['AAA'][0], code)

    def test_smc_position(self):
        self.held('AAA', source='auto_smc')
        self.assert_not_entered()

    def test_smc_ticket_waiting(self):
        self.mk('AAA', 'awaiting', source='auto_smc')
        self.assert_not_entered()

    def test_smc_order_working(self):
        self.mk('AAA', 'pending', source='auto_smc')
        self.assert_not_entered()

    def test_app_form_manual_position(self):
        self.held('AAA', source='manual')
        self.assert_not_entered()

    def test_position_taken_over_from_fyers(self):
        self.held('AAA', source='fyers')
        self.assert_not_entered()

    def test_a_row_of_the_other_book_does_not_block(self):
        self.held('AAA', source='auto_smc', sim=1)                 # a practice-simulation row
        self.rows = [row('AAA', side='SHORT', entry=99.0, stop=101.0)]
        oe._auto_trade(self.db)
        self.assertIn(('auto', 'SHORT', 'pending'), self.orders('AAA'))

    def test_smc_does_not_open_a_stock_held_by_an_app_form_manual_order(self):
        self.set(smc_exec_mode='auto')
        self.held('SSS', source='manual')
        self.opps = [opp('SSS')]
        with patch.object(oe, '_price_map', return_value={}):
            oe._auto_trade_smc(self.db)
        self.assertEqual([x for x in self.orders('SSS') if x[0] == 'auto_smc'], [])
        self.assertEqual(self.verdicts('smc')['SSS'][0], 'in_position')

    def test_app_form_manual_rows_count_in_max_open_positions(self):
        self.held('AAA', source='manual')
        self.mk('BBB', 'pending', source='manual')
        self.assertEqual(oe._slots_left(self.db, self.u, {'max_concurrent_positions': 3}, {}), 1)
        blocked, why, _ = oe._account_gate(self.db, self.u, {'max_concurrent_positions': 2}, {}, 500000.0, {})
        self.assertTrue(blocked); self.assertIn('max concurrent positions (2)', why)


# ---------------------------------------------------------------------------------------------------------
class EA5_OnlyTheBookBeingTradedCounts(EntriesCase):
    """Practice-simulation rows and rows of the other mode never count against the real limits."""

    def test_three_sim_losers_do_not_pause_real_trading(self):
        for s in ('X1', 'X2', 'X3'):
            self.mk(s, 'closed', sim=1, pnl=-100.0, result_r=-1.0, closed_at=UTCNOW)
        blocked, why, _ = oe._account_gate(self.db, self.u, self.sd(), self.cfg, 500000.0, {})
        self.assertFalse(blocked, why)

    def test_three_live_losers_do_not_pause_a_paper_account(self):
        for s in ('X1', 'X2', 'X3'):
            self.mk(s, 'closed', mode='live', pnl=-100.0, result_r=-1.0, closed_at=UTCNOW)
        blocked, why, _ = oe._account_gate(self.db, self.u, self.sd(), self.cfg, 500000.0, {})
        self.assertFalse(blocked, why)

    def test_three_real_losers_still_pause(self):
        for s in ('X1', 'X2', 'X3'):
            self.mk(s, 'closed', pnl=-100.0, result_r=-1.0, closed_at=UTCNOW)
        blocked, why, _ = oe._account_gate(self.db, self.u, self.sd(), self.cfg, 500000.0, {})
        self.assertTrue(blocked); self.assertIn('consecutive losers', why)

    def test_sim_and_other_mode_rows_use_no_position_slot(self):
        self.held('S1', sim=1); self.held('L1', mode='live'); self.held('P1')
        self.assertEqual(oe._slots_left(self.db, self.u, {'max_concurrent_positions': 2}, {}), 1)
        blocked, why, _ = oe._account_gate(self.db, self.u, {'max_concurrent_positions': 2}, {}, 500000.0, {})
        self.assertFalse(blocked, why)

    def test_sim_and_other_mode_rows_are_not_trades_of_the_day(self):
        self.mk('S1', 'closed', sim=1, pnl=1.0, closed_at=UTCNOW)
        self.mk('L1', 'closed', mode='live', pnl=1.0, closed_at=UTCNOW)
        blocked, why, _ = oe._account_gate(self.db, self.u, {'max_trades_per_day': 1}, {}, 500000.0, {})
        self.assertFalse(blocked, why)
        self.mk('AAA', 'closed', sim=1, pnl=1.0, closed_at=UTCNOW)
        self.mk('AAA', 'closed', mode='live', pnl=1.0, closed_at=UTCNOW)
        self.assertEqual(oe._trades_today(self.db, self.u.id, 'AAA', NOW.date().isoformat()), 0)

    def test_a_sim_stop_does_not_block_the_real_reentry(self):
        self.mk('AAA', 'closed', sim=1, pnl=-100.0, result_r=-1.0, closed_at=UTCNOW)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        self.assertIn(('auto', 'LONG', 'pending'), self.orders('AAA'))

    def test_a_real_stop_still_blocks_the_reentry(self):
        self.mk('AAA', 'closed', pnl=-100.0, result_r=-1.0, closed_at=UTCNOW)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        self.assertEqual(self.verdicts()['AAA'][0], 'stopped_today')

    def test_a_sim_stop_does_not_block_the_real_smc_reentry(self):
        self.set(smc_exec_mode='auto')
        self.mk('SSS', 'closed', sim=1, source='auto_smc', pnl=-100.0, result_r=-1.0, closed_at=UTCNOW)
        self.opps = [opp('SSS')]
        with patch.object(oe, '_price_map', return_value={}):
            oe._auto_trade_smc(self.db)
        self.assertIn(('auto_smc', 'LONG', 'pending'), self.orders('SSS'))


# ---------------------------------------------------------------------------------------------------------
class EA6_OnlyOrdersThatEnteredAreTrades(EntriesCase):
    def test_skipped_withdrawn_expired_cancelled_rows_do_not_use_the_per_stock_limit(self):
        self.mk('AAA', 'cancelled', exit_reason='withdrawn')
        self.mk('AAA', 'cancelled', exit_reason='skipped')
        self.mk('AAA', 'cancelled', note='x [not confirmed in time]')
        self.mk('AAA', 'cancelled', note='Auto-cancelled: working order unfilled at session end (intraday rule).')
        self.assertEqual(oe._trades_today(self.db, self.u.id, 'AAA', NOW.date().isoformat()), 0)
        self.rows = [row('AAA')]
        with patch.object(oe, '_declined_today', return_value={}):
            oe._auto_trade(self.db)
        self.assertEqual(self.verdicts()['AAA'][0], 'placed')

    def test_rejected_orders_do_use_it_so_a_stock_the_broker_keeps_rejecting_is_not_resent_all_day(self):
        # (review R3) as before the audit: filled rows + rejected rows of the stock today count
        self.mk('AAA', 'rejected'); self.mk('AAA', 'rejected')
        self.assertEqual(oe._trades_today(self.db, self.u.id, 'AAA', NOW.date().isoformat()), 2)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        self.assertEqual(self.verdicts()['AAA'][0], 'max_trades')
        self.assertEqual(self.db.query(Order).filter_by(symbol='AAA', status='pending').count(), 0)

    def test_filled_orders_do_use_it(self):
        self.mk('AAA', 'closed', pnl=10.0, result_r=0.2, closed_at=UTCNOW, fill_price=100.0, filled_at=UTCNOW)
        self.mk('AAA', 'closed', pnl=10.0, result_r=0.2, closed_at=UTCNOW, fill_price=100.0, filled_at=UTCNOW)
        self.assertEqual(oe._trades_today(self.db, self.u.id, 'AAA', NOW.date().isoformat()), 2)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        self.assertEqual(self.verdicts()['AAA'][0], 'max_trades')          # shipped limit: 2 per stock per day

    def test_the_day_count_ignores_orders_that_never_entered(self):
        self.mk('AAA', 'rejected'); self.mk('BBB', 'cancelled', exit_reason='skipped')
        self.mk('CCC', 'cancelled', exit_reason='withdrawn')
        blocked, why, _ = oe._account_gate(self.db, self.u, {'max_trades_per_day': 1}, {}, 500000.0, {})
        self.assertFalse(blocked, why)
        self.mk('DDD', 'closed', pnl=10.0, closed_at=UTCNOW, fill_price=100.0, filled_at=UTCNOW)
        blocked, why, _ = oe._account_gate(self.db, self.u, {'max_trades_per_day': 1}, {}, 500000.0, {})
        self.assertTrue(blocked); self.assertIn('max trades/day (1)', why)

    def test_an_order_still_working_counts_for_the_day_so_one_pass_cannot_overshoot(self):
        self.mk('AAA', 'pending')
        blocked, why, _ = oe._account_gate(self.db, self.u, {'max_trades_per_day': 1}, {}, 500000.0, {})
        self.assertTrue(blocked); self.assertIn('max trades/day (1)', why)


# ---------------------------------------------------------------------------------------------------------
class EB1_ATicketDoesNotCountAgainstItselfAtConfirm(EntriesCase):
    SETTINGS = {'capital_inr': 500000, 'risk_pct': 1.0, 'max_concurrent_positions': 1, 'orb_exec_mode': 'semi'}

    def confirm(self, t):
        from server.routers import trading
        fn = getattr(trading.confirm_order, '__wrapped__', trading.confirm_order)
        resp = asyncio.run(fn(t.id, user=self.u, db=self.db))
        self.db.expire_all()
        return resp

    def test_the_only_ticket_can_be_confirmed_with_a_limit_of_one(self):
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        t = self.db.query(Order).filter_by(symbol='AAA').one()
        self.assertEqual(t.status, 'awaiting')
        blocked, why, _ = oe._account_gate(self.db, self.u, self.sd(), self.cfg, 500000.0, {}, for_confirm=True)
        self.assertFalse(blocked, why)
        resp = self.confirm(t)
        self.assertIsInstance(resp, dict, getattr(resp, 'body', None))
        self.assertEqual(self.db.get(Order, t.id).status, 'pending')

    def test_n_waiting_tickets_with_limit_n_are_confirmed_one_after_another_and_the_next_is_refused(self):
        self.set(max_concurrent_positions=2)
        self.rows = [row('AAA'), row('BBB'), row('CCC')]
        oe._auto_trade(self.db)
        a, b = (self.db.query(Order).filter_by(symbol=s).one() for s in ('AAA', 'BBB'))
        self.assertEqual(self.orders('CCC'), [])                      # the engine prepares no more tickets than the limit
        c = self.mk('CCC', 'awaiting')                                # (a third one, however it came to be)
        self.assertIsInstance(self.confirm(a), dict)
        self.assertIsInstance(self.confirm(b), dict)
        resp = self.confirm(c)
        self.assertEqual(getattr(resp, 'status_code', None), 409)
        self.assertIn(b'max concurrent positions (2)', resp.body)
        self.assertEqual(self.db.get(Order, c.id).status, 'awaiting')

    def test_a_ticket_is_refused_when_confirmed_or_open_positions_already_fill_the_limit(self):
        self.held('ZZZ')
        t = self.mk('AAA', 'awaiting')
        self.rows = [row('AAA')]
        resp = self.confirm(t)
        self.assertEqual(getattr(resp, 'status_code', None), 409)
        self.assertIn(b'max concurrent positions (1)', resp.body)

    def test_the_engine_still_prepares_no_ticket_beyond_the_limit(self):
        self.rows = [row('AAA'), row('BBB')]
        oe._auto_trade(self.db)
        oe._auto_trade(self.db)
        self.assertEqual(self.orders('AAA'), [('auto', 'LONG', 'awaiting')])
        self.assertEqual(self.orders('BBB'), [])
        blocked, why, _ = oe._account_gate(self.db, self.u, self.sd(), self.cfg, 500000.0, {})
        self.assertTrue(blocked); self.assertIn('max concurrent positions (1)', why)

    def test_a_ticket_is_not_a_trade_of_the_day_at_confirm(self):
        self.mk('AAA', 'awaiting')
        args = (self.db, self.u, {'max_trades_per_day': 1}, {}, 500000.0, {})
        self.assertFalse(oe._account_gate(*args, for_confirm=True)[0])
        self.assertTrue(oe._account_gate(*args)[0])


# ---------------------------------------------------------------------------------------------------------
class EB2_NoPriceNeverBooksTheTarget(EntriesCase):
    def pos(self, sim=0):
        return self.held('SMC1', source='auto_smc', target=110.0, init_stop=98.0, sim=sim)

    def assert_flat(self, pos):
        self.db.refresh(pos)
        self.assertEqual(pos.status, 'closed')
        self.assertEqual(pos.exit_price, 100.0)                     # the entry fill: flat, never the target (110)
        self.assertLessEqual(pos.pnl, 0.0); self.assertGreater(pos.pnl, -5.0)   # flat, less the round trip's charges
        self.assertIn('no price', pos.note)

    def test_square_off(self):
        pos = self.pos()
        self.now = datetime(2026, 12, 15, 15, 1, tzinfo=IST)
        oe._square_off_paper(self.db)
        self.assert_flat(pos)
        self.assertEqual(pos.exit_reason, 'square_off')

    def test_square_off_with_a_price_uses_the_price(self):
        pos = self.pos()
        self.rows = [row('SMC1', entry=104.0)]
        self.now = datetime(2026, 12, 15, 15, 1, tzinfo=IST)
        oe._square_off_paper(self.db)
        self.db.refresh(pos)
        self.assertAlmostEqual(pos.exit_price, 104.0, delta=0.05)
        self.assertGreater(pos.pnl, 35.0)

    def test_loss_limit_flatten(self):
        pos = self.pos()
        self.assertEqual(oe._flatten_user_auto(self.db, self.u, {}, self.cfg, 'daily loss limit hit'), 1)
        self.db.commit()
        self.assert_flat(pos)
        self.assertEqual(pos.exit_reason, 'killswitch')

    def test_simulation_square_off(self):
        self.u.sim_enabled = 1; self.db.commit()
        pos = self.pos(sim=1)
        with patch.object(oe.scanners, 'radar_state', return_value={'data_mode': 'live', 'all': [], 'session_closed': True}):
            oe._square_off_sim(self.db)
        self.assert_flat(pos)


# ---------------------------------------------------------------------------------------------------------
class EA7_LiquidityCapAppliesToSmc(EntriesCase):
    SETTINGS = {'capital_inr': 500000, 'risk_pct': 1.0, 'smc_exec_mode': 'auto'}
    CFG_EXTRA = {'fill_max_pct_daily_turnover': 2.0}

    def run_smc(self):
        with patch.object(oe, '_price_map', return_value={}):
            oe._auto_trade_smc(self.db)

    def test_order_too_large_for_the_stocks_turnover_is_not_placed(self):
        # 0.5% of 5,00,000 = 2,500 risk / 2 per share = 1,250 shares x 100 = 1.25 lakh = 0.0125 cr > 2% of 0.5 cr
        self.opps = [opp('SSS')]
        self.rows = [row('SSS', turnover=0.5, state='WATCHING', side=None)]
        self.run_smc()
        self.assertEqual(self.orders('SSS'), [])
        code, why = self.verdicts('smc')['SSS']
        self.assertEqual(code, 'too_large'); self.assertIn('turnover', why)

    def test_a_liquid_stock_is_placed(self):
        self.opps = [opp('SSS')]
        self.rows = [row('SSS', turnover=900, state='WATCHING', side=None)]
        self.run_smc()
        self.assertEqual(self.orders('SSS'), [('auto_smc', 'LONG', 'pending')])

    def test_a_turnover_figure_on_the_opportunity_itself_is_used_first(self):
        self.opps = [dict(opp('SSS'), turnover_cr=0.5)]
        self.rows = [row('SSS', turnover=900, state='WATCHING', side=None)]
        self.run_smc()
        self.assertEqual(self.orders('SSS'), [])

    def test_no_figure_anywhere_is_not_invented(self):
        self.opps = [opp('SSS')]
        self.rows = []
        self.run_smc()
        self.assertEqual(self.orders('SSS'), [('auto_smc', 'LONG', 'pending')])


# ---------------------------------------------------------------------------------------------------------
class EA8_VerdictReasonsAreTrue(EntriesCase):
    def why(self, sym='AAA', strategy='orb'):
        return self.verdicts(strategy)[sym]

    # ---- entry hours
    def test_before_the_open(self):
        self.now = datetime(2026, 12, 15, 9, 10, tzinfo=IST)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        code, why = self.why()
        self.assertEqual(code, 'entry_hours')
        self.assertIn('09:15', why); self.assertIn('not opened yet', why); self.assertNotIn('14:30', why)

    def test_midday_window(self):
        self.cfg.update(orb_no_entry_start='12:00', orb_no_entry_end='13:00')
        self.now = datetime(2026, 12, 15, 12, 20, tzinfo=IST)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        code, why = self.why()
        self.assertEqual(code, 'entry_hours')
        self.assertIn('12:00', why); self.assertIn('13:00', why); self.assertNotIn('14:30', why)

    def test_after_the_cutoff_names_the_cutoff_and_the_time(self):
        self.set(new_trade_cutoff='14:10')
        self.now = datetime(2026, 12, 15, 14, 42, tzinfo=IST)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        code, why = self.why()
        self.assertEqual(code, 'entry_hours')
        self.assertIn('14:10', why); self.assertIn('14:42', why)

    # ---- margin
    def margin_case(self, reply):
        self.cfg['paper_margin_gate'] = True
        self.rows = [row('AAA')]
        kw = {'side_effect': reply} if isinstance(reply, Exception) else {'return_value': reply}
        with patch('server.broker_orders.fetch_order_margin', **kw):
            oe._auto_trade(self.db)
        self.assertEqual(self.orders('AAA'), [])
        return self.why()

    def test_margin_could_not_be_read(self):
        code, why = self.margin_case(RuntimeError('timeout'))
        self.assertEqual(code, 'margin_unreadable')
        self.assertIn('could not be read', why); self.assertNotIn('Not enough', why)

    def test_leverage_below_the_floor(self):
        code, why = self.margin_case({'margin_total': 250000.0, 'margin_avail': 900000.0})   # 2,500 sh x 100 / 2.5L = 1x
        self.assertEqual(code, 'no_leverage')
        self.assertIn('leverage', why); self.assertNotIn('Not enough', why)

    def test_not_enough_margin(self):
        self.PARITY = (None, None, 450000.0, set())                     # 4.5 lakh of the 5 lakh already blocked
        code, why = self.margin_case({'margin_total': 100000.0, 'margin_avail': 0.0})   # 2.5x leverage: fine
        self.assertEqual(code, 'margin'); self.assertIn('Not enough', why)
        self.assertNotIn('leverage', why); self.assertNotIn('turnover', why)

    def test_order_too_large_for_turnover(self):
        self.cfg['fill_max_pct_daily_turnover'] = 2.0
        self.rows = [row('AAA', turnover=0.5), row('BIG', turnover=900, state='WATCHING')]
        oe._auto_trade(self.db)
        code, why = self.why()
        self.assertEqual(code, 'too_large'); self.assertIn('turnover', why)

    # ---- not placed
    def test_not_sent_does_not_point_to_a_row_that_does_not_exist(self):
        self.rows = [row('AAA')]
        with patch.object(oe, '_place_auto_order', return_value=None):
            oe._auto_trade(self.db)
        code, why = self.why()
        self.assertEqual(code, 'not_placed')
        self.assertNotIn('Trades page', why); self.assertIn('not sent', why)

    def test_rejected_points_to_the_rejected_row(self):
        self.rows = [row('AAA')]

        def reject(db, u, **kw):
            return self.mk('AAA', 'rejected', note='x [LIVE REJECTED: RMS]')
        with patch.object(oe, '_place_auto_order', side_effect=reject):
            oe._auto_trade(self.db)
        code, why = self.why()
        self.assertEqual(code, 'not_placed'); self.assertIn('rejected', why); self.assertIn('Trades page', why)

    def test_cooldown_after_a_refusal_says_so(self):
        import time
        self.rows = [row('AAA')]
        oe._ENTRY_COOLDOWN[(self.u.id, 'AAA')] = time.time()
        with patch.object(oe, '_place_auto_order', return_value=None):
            oe._auto_trade(self.db)
        self.assertIn('refused', self.why()[1])

    # ---- size
    def test_no_capital_is_not_reported_as_risk_too_small(self):
        self.rows = [row('AAA')]
        with patch.object(oe, '_trading_capital', return_value=0.0):
            oe._auto_trade(self.db)
        code, why = self.why()
        self.assertEqual(code, 'size')
        self.assertIn('capital', why); self.assertIn('0', why); self.assertNotIn('too small to buy', why)

    def test_risk_too_small_keeps_its_text(self):
        self.set(capital_inr=10000, risk_pct=0.5)                       # 50 risk / 200 per share
        self.rows = [row('AAA', entry=1000.0, stop=800.0)]
        oe._auto_trade(self.db)
        code, why = self.why()
        self.assertEqual(code, 'size'); self.assertIn('too small to buy', why)

    def test_smc_no_capital_records_a_verdict(self):
        self.set(smc_exec_mode='auto')
        self.opps = [opp('SSS')]
        with patch.object(oe, '_trading_capital', return_value=0.0), patch.object(oe, '_price_map', return_value={}):
            oe._auto_trade_smc(self.db)
        code, why = self.why('SSS', 'smc')
        self.assertEqual(code, 'size'); self.assertIn('capital', why)

    # ---- SMC: a verdict whenever a setup is turned away
    def smc(self):
        self.set(smc_exec_mode='auto')
        self.opps = [opp('SSS')]
        with patch.object(oe, '_price_map', return_value={}):
            oe._auto_trade_smc(self.db)
        self.assertEqual(self.orders('SSS'), [])
        return self.why('SSS', 'smc')

    def test_smc_stop_trading(self):
        self.set(trading_halted=True)
        code, why = self.smc()
        self.assertEqual(code, 'account'); self.assertIn('halted', why)

    def test_smc_before_ten(self):
        self.now = datetime(2026, 12, 15, 9, 40, tzinfo=IST)
        code, why = self.smc()
        self.assertEqual(code, 'entry_hours'); self.assertIn('10:00', why)

    def test_smc_before_the_open(self):
        self.now = datetime(2026, 12, 15, 9, 5, tzinfo=IST)
        code, why = self.smc()
        self.assertEqual(code, 'entry_hours'); self.assertIn('09:15', why)

    def test_smc_after_the_cutoff(self):
        self.now = datetime(2026, 12, 15, 14, 40, tzinfo=IST)
        code, why = self.smc()
        self.assertEqual(code, 'entry_hours'); self.assertIn('14:30', why); self.assertIn('14:40', why)

    def test_smc_broker_unreadable(self):
        self.PARITY = None
        code, why = self.smc()
        self.assertEqual(code, 'no_broker')

    def test_smc_stale_placed_verdict_is_replaced_once_trading_is_stopped(self):
        self.set(smc_exec_mode='auto')
        self.opps = [opp('SSS')]
        with patch.object(oe, '_price_map', return_value={}):
            oe._auto_trade_smc(self.db)
            self.assertEqual(self.why('SSS', 'smc')[0], 'placed')
            o = self.db.query(Order).filter_by(symbol='SSS').one()
            o.status, o.closed_at, o.pnl, o.result_r = 'closed', UTCNOW, 5.0, 0.1
            self.db.commit()
            self.set(trading_halted=True)
            oe._auto_trade_smc(self.db)
        self.assertEqual(self.why('SSS', 'smc')[0], 'account')


# ---------------------------------------------------------------------------------------------------------
class EC_SettingsTruth(EntriesCase):
    def gate(self):
        return oe._account_gate(self.db, self.u, self.sd(), self.cfg, 500000.0, {})

    def test_a_global_halt_stops_a_user_whose_own_switch_is_off(self):
        self.cfg['trading_halted'] = True
        self.set(trading_halted=False)
        blocked, why, flatten = self.gate()
        self.assertTrue(blocked); self.assertIn('halted', why); self.assertFalse(flatten)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        self.assertEqual(self.orders('AAA'), [])

    def test_a_global_halt_stops_a_user_with_no_setting(self):
        self.cfg['trading_halted'] = True
        self.assertTrue(self.gate()[0])

    def test_the_users_own_switch_still_works(self):
        self.set(trading_halted=True)
        blocked, why, _ = self.gate()
        self.assertTrue(blocked); self.assertIn('manual kill switch', why)
        self.set(trading_halted=False)
        self.assertFalse(self.gate()[0])

    def test_square_off_after_1519_is_rejected(self):
        for v in ('15:20', '15:30', '23:59'):
            with self.assertRaises(ControlError):
                validate_config_patch({'square_off_time': v})
            with self.assertRaises(ControlError):
                validate_config_patch({'square_off_time': v}, allowed_keys=USER_EDITABLE)
        self.assertEqual(validate_config_patch({'square_off_time': '15:19'}), {'square_off_time': '15:19'})

    def test_cutoff_later_than_square_off_is_rejected(self):
        with self.assertRaises(ControlError):
            check_trading_times({'new_trade_cutoff': '15:05', 'square_off_time': '15:00'})
        check_trading_times({'new_trade_cutoff': '15:00', 'square_off_time': '15:00'})
        check_trading_times({'new_trade_cutoff': '14:30', 'square_off_time': '15:00'})
        check_trading_times({})

    def patch_settings(self, body):
        from server import main

        class Req:
            async def json(self_inner):
                return body
        with patch.object(main, 'load_config', side_effect=lambda *a, **k: self.cfg):
            resp = asyncio.run(main.api_patch_settings(Req(), user=self.u, db=self.db))
        self.db.expire_all()
        return resp

    def test_settings_api_rejects_a_cutoff_after_the_users_square_off(self):
        resp = self.patch_settings({'new_trade_cutoff': '15:10'})            # square-off is the shipped 15:00
        self.assertEqual(getattr(resp, 'status_code', None), 400)
        self.assertNotIn('new_trade_cutoff', self.u.settings.data)
        resp = self.patch_settings({'square_off_time': '14:00'})             # cutoff is the shipped 14:30
        self.assertEqual(getattr(resp, 'status_code', None), 400)
        resp = self.patch_settings({'square_off_time': '15:25'})
        self.assertEqual(getattr(resp, 'status_code', None), 400)
        resp = self.patch_settings({'new_trade_cutoff': '15:10', 'square_off_time': '15:15'})
        self.assertIsInstance(resp, dict)
        self.assertEqual((resp['new_trade_cutoff'], resp['square_off_time']), ('15:10', '15:15'))

    def test_settings_api_shows_a_global_halt_separately(self):
        # (review R4) the user's own switch and the administrator's halt are reported apart, so the page can say
        # which one stops trading and never shows "Trading is on" after a Resume under a global halt
        from server import main
        self.set(trading_halted=False)
        with patch.object(main, 'load_config', side_effect=lambda *a, **k: self.cfg):
            r = main.api_get_settings(self.u)
            self.assertEqual((r['trading_halted'], r['trading_halted_global']), (False, False))
            self.cfg['trading_halted'] = True
            r = main.api_get_settings(self.u)
            self.assertEqual((r['trading_halted'], r['trading_halted_global']), (False, True))
        r = self.patch_settings({'trading_halted': False})
        self.assertEqual((r['trading_halted'], r['trading_halted_global']), (False, True))

    def test_the_settings_page_shows_an_administrator_halt(self):
        for f in ('AutoTrade.jsx', 'Trades.jsx'):
            with open(os.path.join(ROOT, 'web', 'src', f), encoding='utf-8') as fh:
                src = fh.read()
            self.assertIn('trading_halted_global', src, f)
            self.assertIn('halted by the administrator', src, f)

    def test_fallback_defaults_equal_config_json(self):
        self.assertEqual(SHIPPED['square_off_time'], oe._DEFAULT_SQUARE_OFF)
        self.assertEqual(SHIPPED['max_trades_per_symbol'], oe._DEFAULT_MAX_TRADES_PER_SYMBOL)
        self.assertEqual(SHIPPED['new_trade_cutoff'], '14:30')

    def test_square_off_default_when_config_has_no_value(self):
        self.cfg.pop('square_off_time')
        pos = self.held('AAA')
        self.rows = [row('AAA')]
        self.now = datetime(2026, 12, 15, 15, 1, tzinfo=IST)
        oe._square_off_paper(self.db)
        self.db.refresh(pos)
        self.assertEqual(pos.status, 'closed')

    def test_trades_per_stock_default_when_config_has_no_value(self):
        self.cfg.pop('max_trades_per_symbol')
        for _ in range(2):
            self.mk('AAA', 'closed', pnl=10.0, result_r=0.2, closed_at=UTCNOW, fill_price=100.0, filled_at=UTCNOW)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        self.assertEqual(self.verdicts()['AAA'][0], 'max_trades')


# ---------------------------------------------------------------------------------------------------------
class ShippedOrbWindowTest(EntriesCase):
    """Owner 2026-12-23: ORB opens new trades only before 10:30 (5-year replay of the real engine: entries after
    10:30 lose). The SHIPPED config.json window, not a test override."""
    CFG_EXTRA = {'orb_no_entry_start': SHIPPED['orb_no_entry_start'], 'orb_no_entry_end': SHIPPED['orb_no_entry_end']}

    def test_shipped_values(self):
        self.assertEqual((SHIPPED['orb_no_entry_start'], SHIPPED['orb_no_entry_end']), ('10:30', '15:30'))
        self.assertEqual(SHIPPED['orb_rvol_mode'], 'cumulative')
        self.assertEqual(SHIPPED['min_net_reward_risk'], 2.0)

    def test_orb_enters_before_1030(self):
        self.now = datetime(2026, 12, 15, 10, 25, tzinfo=IST)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        self.assertEqual(self.orders('AAA'), [('auto', 'LONG', 'pending')])   # the limit at the level

    def test_orb_does_not_enter_from_1030(self):
        for hh, mm in ((10, 30), (11, 45), (14, 0)):
            self.now = datetime(2026, 12, 15, hh, mm, tzinfo=IST)
            self.rows = [row('AAA')]
            oe._auto_trade(self.db)
            self.assertEqual(self.orders('AAA'), [], f'{hh}:{mm:02d}')
            self.assertEqual(self.verdicts()['AAA'][0], 'entry_hours')


# ---------------------------------------------------------------------------------------------------------
class ReviewFollowUps(EntriesCase):
    """Independent review of the ENTRIES fix set (probes R1-R5 in review_entries/probe_review.py)."""

    # R1: orders placed from the radar's place-order button are stored with source 'signal'
    def test_a_signal_order_uses_a_position_slot(self):
        self.mk('BBB', 'open', source='signal', fill_price=100.0, filled_at=UTCNOW)
        blocked, why, _ = oe._account_gate(self.db, self.u, {'max_concurrent_positions': 1}, {}, 500000.0, {})
        self.assertTrue(blocked); self.assertIn('max concurrent positions (1)', why)
        self.assertEqual(oe._slots_left(self.db, self.u, {'max_concurrent_positions': 2}, {}), 1)

    def test_the_engine_does_not_open_past_the_limit_next_to_a_signal_order(self):
        self.set(max_concurrent_positions=1)
        self.mk('BBB', 'open', source='signal', fill_price=100.0, filled_at=UTCNOW)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        self.assertEqual(self.orders('AAA'), [])

    def test_the_engine_does_not_open_a_stock_held_by_a_signal_order(self):
        self.held('AAA', source='signal')
        self.rows = [row('AAA', side='SHORT', entry=99.0, stop=101.0)]
        oe._auto_trade(self.db)
        self.assertEqual([x for x in self.orders('AAA') if x[0] == 'auto'], [])

    def place(self, source):
        from server.routers import trading

        class Req:
            async def json(self_inner):
                return {'symbol': 'NSE:QQQ-EQ', 'side': 'LONG', 'qty': 1, 'entry': 100, 'stop': 99, 'source': source}
        fn = getattr(trading.place_order, '__wrapped__', trading.place_order)
        with patch.object(oe, '_price_map', return_value={}):
            return asyncio.run(fn(Req(), user=self.u, db=self.db))

    def test_place_order_stores_only_a_form_source(self):
        self.u.sim_enabled = 1; self.db.commit()          # practice: no broker needed for a form order
        for sent, stored in (('signal', 'signal'), ('manual', 'manual'), ('auto', 'manual'), ('auto_smc', 'manual'),
                             ('fyers', 'manual'), (None, 'manual')):
            r = self.place(sent)
            self.assertIsInstance(r, dict, getattr(r, 'body', None))
            self.assertEqual(self.db.get(Order, r['id']).source, stored, sent)

    # R2: reversal exits act only on the book being traded
    def reversal_on(self, pos):
        self.rows = [row(pos.symbol, side='SHORT', entry=99.0, stop=101.0)]
        oe._auto_trade(self.db)
        self.db.refresh(pos)
        return pos

    def test_a_practice_signal_never_closes_a_real_paper_row(self):
        for mode in ('manual', 'auto'):
            self.set(orb_exec_mode=mode)
            self.u.sim_enabled = 1; self.db.commit()
            pos = self.held('AAA', sim=0)
            self.assertEqual(self.reversal_on(pos).status, 'open', mode)
            pos.status = 'closed'; self.db.commit()

    def test_a_practice_signal_closes_a_practice_row(self):
        self.u.sim_enabled = 1; self.db.commit()
        pos = self.held('AAA', sim=1)
        self.assertEqual(self.reversal_on(pos).exit_reason, 'reversal')

    def test_a_live_user_s_leftover_paper_row_is_not_touched(self):
        self.u.trading_mode = 'live'; self.db.commit()
        self.set(orb_exec_mode='manual')
        pos = self.held('AAA', mode='paper')
        with patch.object(oe, '_alert') as alert, patch.object(oe, '_live_creds', return_value=(None, None)):
            self.assertEqual(self.reversal_on(pos).status, 'open')
        alert.assert_not_called()                                  # no false "broker login missing" alert

    # R5: two Confirms at once with one free slot
    def test_two_confirms_racing_for_the_last_slot_never_both_fire(self):
        from server.routers import trading
        self.set(max_concurrent_positions=1, orb_exec_mode='semi')
        a, b = self.mk('AAA', 'awaiting'), self.mk('BBB', 'awaiting')
        self.rows = [row('AAA'), row('BBB')]                       # both signals still stand
        fn = getattr(trading.confirm_order, '__wrapped__', trading.confirm_order)
        # both gate checks ran before either claimed (the race): the gate passes for both
        with patch.object(oe, '_account_gate', return_value=(False, '', False)):
            ra = asyncio.run(fn(a.id, user=self.u, db=self.db))
            rb = asyncio.run(fn(b.id, user=self.u, db=self.db))
        self.db.expire_all()
        self.assertIsInstance(ra, dict, getattr(ra, 'body', None))
        self.assertEqual(getattr(rb, 'status_code', None), 409)
        self.assertIn(b'max concurrent positions (1)', rb.body)
        self.assertEqual((self.db.get(Order, a.id).status, self.db.get(Order, b.id).status), ('pending', 'awaiting'))

    # 6: times clamped where the engine reads them
    def test_a_stored_cutoff_after_the_square_off_opens_nothing_after_the_square_off(self):
        self.set(new_trade_cutoff='15:10', square_off_time='15:00')      # stored before the check existed
        self.now = datetime(2026, 12, 15, 15, 5, tzinfo=IST)
        self.rows = [row('AAA')]
        oe._auto_trade(self.db)
        self.assertEqual(self.orders('AAA'), [])
        self.assertEqual(self.verdicts()['AAA'][0], 'entry_hours')
        self.assertIn('15:00', self.verdicts()['AAA'][1])

    def test_a_stored_square_off_after_1519_squares_off_at_1519(self):
        self.set(square_off_time='15:30')
        pos = self.held('AAA')
        self.rows = [row('AAA')]
        self.now = datetime(2026, 12, 15, 15, 19, tzinfo=IST)
        oe._square_off_paper(self.db)
        self.db.refresh(pos)
        self.assertEqual((pos.status, pos.exit_reason), ('closed', 'square_off'))

    def test_trading_times_clamp(self):
        self.assertEqual(oe._trading_times({'new_trade_cutoff': '15:10', 'square_off_time': '15:00'}, {}),
                         ('15:00', '15:00'))
        self.assertEqual(oe._trading_times({'square_off_time': '15:45'}, {'new_trade_cutoff': '15:30'}),
                         ('15:19', '15:19'))
        self.assertEqual(oe._trading_times({}, SHIPPED), ('14:30', '15:00'))
        self.assertEqual(oe._trading_times({}, {}), ('14:30', '15:00'))

    # 7: no SMC radar read on every pass just to record an hours / blocked verdict
    def test_smc_reads_the_radar_at_most_once_per_reason_per_day_for_a_verdict(self):
        from unittest.mock import MagicMock
        self.set(smc_exec_mode='auto')
        self.opps = [opp('SSS')]
        calls = MagicMock(side_effect=lambda db, u: {'opportunities': self.opps})
        self.now = datetime(2026, 12, 15, 9, 40, tzinfo=IST)
        with patch.object(oe.scanners, 'smc_state', calls):
            for _ in range(3):
                oe._auto_trade_smc(self.db)
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(self.verdicts('smc')['SSS'][0], 'entry_hours')
        self.now = datetime(2026, 12, 15, 14, 45, tzinfo=IST)              # a new reason: one more read
        with patch.object(oe.scanners, 'smc_state', calls):
            for _ in range(3):
                oe._auto_trade_smc(self.db)
        self.assertEqual(calls.call_count, 2)   # (the stored wording is not rewritten for the same code: _save_verdicts)

    # 8: manual Close of a paper row with no price; blocked_manual scoped to the book
    def test_manual_close_of_a_paper_row_with_no_price_is_flat_never_the_target(self):
        from server.routers import trading
        pos = self.held('AAA', target=110.0)

        class Req:
            async def json(self_inner):
                return {}
        fn = getattr(trading.close_order, '__wrapped__', trading.close_order)
        with patch.object(oe, '_price_map', return_value={}):
            r = asyncio.run(fn(pos.id, Req(), user=self.u, db=self.db))
        self.assertIsInstance(r, dict, getattr(r, 'body', None))
        self.db.refresh(pos)
        self.assertEqual((pos.status, pos.exit_price), ('closed', 100.0))

    def test_manual_exits_of_another_book_do_not_block_reentry(self):
        self.mk('AAA', 'closed', exit_reason='manual', closed_at=UTCNOW, mode='live')
        self.mk('BBB', 'closed', exit_reason='manual', closed_at=UTCNOW, sim=1)
        self.mk('CCC', 'closed', exit_reason='manual', closed_at=UTCNOW)
        with patch.object(oe, '_manual_positions', return_value={}), patch.object(oe, '_fyers_held', return_value=set()):
            ctx = REAL_PARITY_CTX(self.db, self.u, dict(self.cfg, paper_margin_gate=False))
        self.assertEqual(ctx[3], {'CCC'})


if __name__ == '__main__':
    unittest.main()
