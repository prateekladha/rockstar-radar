"""A semi ticket is never fired after its signal is withdrawn (2026-12-16 GLENMARK: a provisional RETEST_READY was
overturned 17 s later by its official candle -> RISK_FAIL, and the ticket was still confirmable)."""
import asyncio
import json
import unittest
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server import order_engine as oe, scanners
from server.models import Base, Household, Order, Settings, User
from server.routers import trading

NOW = datetime(2026, 12, 16, 9, 36, tzinfo=IST)


def radar(state='RETEST_READY', side='LONG', **kw):
    return {'data_mode': 'live', 'all': [{'symbol': 'NSE:GLENMARK-EQ', 'state': state, 'underlying_state': state,
                                          'side': side, 'reason': kw.get('reason', '')}]}


class SignalWithdrawnTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='t@example.test', name='T', trading_mode='paper'); self.db.add(self.u)
        self.db.flush()
        self.db.add(Settings(user_id=self.u.id, data={'capital_inr': 1000000, 'risk_pct': 0.1}))
        self.o = Order(user_id=self.u.id, symbol='NSE:GLENMARK-EQ', side='LONG', qty=3, entry=3115.45, stop=3057.57,
                       status='awaiting', mode='paper', source='auto', order_type='market', created_at=datetime(2026, 12, 16, 4, 5))
        self.db.add(self.o); self.db.commit()
        self.state = radar()
        for p in (patch('radar.utils.now_ist', return_value=NOW),
                  patch.object(scanners, 'radar_state', side_effect=lambda db, u: self.state)):
            p.start(); self.addCleanup(p.stop)

    def test_still_valid_while_retest_ready_on_the_same_side(self):
        self.assertEqual(oe._signal_still_valid(self.db, self.u, self.o), (True, ''))
        self.state = radar(side='SHORT')
        self.assertFalse(oe._signal_still_valid(self.db, self.u, self.o)[0])

    def test_the_engine_cancels_a_ticket_whose_signal_was_withdrawn(self):
        self.state = radar('RISK_FAIL', reason='Nearest-target net R:R 0.33 < 0.5')
        self.assertEqual(oe._expire_awaiting(self.db), 1)
        self.db.refresh(self.o)
        self.assertEqual(self.o.status, 'cancelled')
        self.assertIn('signal withdrawn before confirmation', self.o.note)
        self.assertIn('RISK_FAIL', self.o.note)

    def test_a_standing_signal_and_an_unreadable_radar_leave_the_ticket_alone(self):
        self.assertEqual(oe._expire_awaiting(self.db), 0)
        self.state = {'data_mode': 'offline'}
        self.assertEqual(oe._expire_awaiting(self.db), 0)          # can't see it: don't cancel, don't fire
        self.db.refresh(self.o)
        self.assertEqual(self.o.status, 'awaiting')

    def test_confirm_refuses_and_cancels_after_a_withdrawal(self):
        self.state = radar('RISK_FAIL', reason='Nearest-target net R:R 0.33 < 0.5')
        with patch.object(oe, '_account_gate', return_value=(False, '', False)), \
             patch.object(oe, '_price_map', return_value={}):
            r = asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db))
        self.assertEqual(r.status_code, 409)
        self.assertIn('withdrawn', json.loads(r.body)['error'])
        self.db.refresh(self.o)
        self.assertEqual(self.o.status, 'cancelled')

    def test_confirm_refuses_without_cancelling_when_the_radar_cannot_be_read(self):
        self.state = {'data_mode': 'offline'}
        with patch.object(oe, '_account_gate', return_value=(False, '', False)), \
             patch.object(oe, '_price_map', return_value={}):
            r = asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db))
        self.assertEqual(r.status_code, 409)
        self.db.refresh(self.o)
        self.assertEqual(self.o.status, 'awaiting')                 # the user can try again in a moment


    def test_a_skipped_signal_is_not_prepared_again_but_a_new_one_is(self):
        from datetime import timedelta
        self.o.status, self.o.note, self.o.closed_at = 'cancelled', 'Auto trade [SKIPPED]', datetime(2026, 12, 16, 4, 6)
        self.db.commit()
        declined = oe._declined_today(self.db, self.u, 'auto')
        self.assertIn(('GLENMARK', 'LONG'), declined)
        same = {'state_changed_at': '2026-12-16T09:35:00+05:30'}         # the signal that was skipped
        later = {'state_changed_at': '2026-12-16T11:10:00+05:30'}        # a new retest later in the day
        self.assertTrue(oe._same_signal(same, declined[('GLENMARK', 'LONG')]))
        self.assertFalse(oe._same_signal(later, declined[('GLENMARK', 'LONG')]))
        self.assertTrue(oe._same_signal({}, declined[('GLENMARK', 'LONG')]))   # unknown: never re-offered
        self.assertNotIn(('GLENMARK', 'SHORT'), declined)


    def test_a_real_retest_after_a_withdrawal_is_valid(self):
        # retest_withdrawn stays set on the row after a withdrawal; it only means "withdrawn" while back at CONFIRMED
        self.state = radar(); self.state['all'][0]['retest_withdrawn'] = True
        self.assertEqual(oe._signal_still_valid(self.db, self.u, self.o), (True, ''))
        self.state = radar('CONFIRMED'); self.state['all'][0]['retest_withdrawn'] = True
        self.assertFalse(oe._signal_still_valid(self.db, self.u, self.o)[0])

    def test_an_unreadable_or_partial_radar_never_cancels(self):
        for st in ({'offline': True, 'data_mode': 'live', 'warming': True},     # scanner timeout / warming up
                   {'data_mode': 'live', 'fallback': True, 'all': []},          # the household's shared feed
                   {'data_mode': 'live', 'all': []}):                           # the stock is not on the radar
            self.state = st
            self.assertEqual(oe._expire_awaiting(self.db), 0)
        self.db.refresh(self.o)
        self.assertEqual(self.o.status, 'awaiting')

    def test_smc_unreadable_or_missing_never_cancels(self):
        self.o.source = 'auto_smc'; self.db.commit()
        for st in ({'offline': True, 'data_mode': 'none'}, {'offline': True, 'opportunities': []},
                   {'opportunities': []}):
            with patch.object(scanners, 'smc_state', return_value=st):
                self.assertEqual(oe._expire_awaiting(self.db), 0)
        with patch.object(scanners, 'smc_state', return_value={'opportunities': [
                {'symbol': 'NSE:GLENMARK-EQ', 'trade': {'side': 'SHORT'}}]}):
            self.assertEqual(oe._expire_awaiting(self.db), 1)          # still there, but no plan on this side

    def test_a_cancel_never_overwrites_a_confirm_that_won_the_race(self):
        self.state = radar('RISK_FAIL')
        real = oe._signal_still_valid
        def confirm_meanwhile(*a, **k):                                  # Confirm claims the row while we read
            self.db.query(Order).filter_by(id=self.o.id).update({'status': 'pending', 'broker_order_id': 'X1'})
            return real(*a, **k)
        with patch.object(oe, '_signal_still_valid', side_effect=confirm_meanwhile):
            self.assertEqual(oe._expire_awaiting(self.db), 0)
        self.db.commit(); self.db.refresh(self.o)
        self.assertEqual((self.o.status, self.o.broker_order_id), ('pending', 'X1'))


    def test_confirm_waits_for_the_official_candle_without_cancelling(self):
        self.state = radar(); self.state['all'][0]['provisional'] = True
        ok, why = oe._signal_still_valid(self.db, self.u, self.o)
        self.assertFalse(ok); self.assertIn('could not be checked yet', why)
        self.assertEqual(oe._expire_awaiting(self.db), 0)                  # kept: not withdrawn, just early
        self.state['all'][0]['provisional'] = False
        self.assertEqual(oe._signal_still_valid(self.db, self.u, self.o), (True, ''))


    def test_the_live_trades_push_carries_semi_tickets(self):
        with patch.object(oe, '_price_map', return_value={}):
            snap = trading.trades_snapshot(self.db, self.u, 'paper')
        self.assertEqual([o['id'] for o in snap['awaiting']['items']], [self.o.id])
        self.assertIsNone(snap['awaiting']['items'][0]['ltp'])             # no live price known: shown as a dash
        # The ticket carries the stock's current price, so the page can show CMP next to the prepared entry.
        sym = self.o.symbol.replace('NSE:', '').replace('-EQ', '')
        with patch.object(oe, '_price_map', return_value={sym: 123.45}):
            snap = trading.trades_snapshot(self.db, self.u, 'paper')
        self.assertEqual(snap['awaiting']['items'][0]['ltp'], 123.45)
        self.assertIsNone(snap['awaiting']['items'][0]['unrealized'])      # not a position: no P&L invented
        self.o.status = 'cancelled'; self.db.commit()
        with patch.object(oe, '_price_map', return_value={}):
            snap = trading.trades_snapshot(self.db, self.u, 'paper')
        self.assertEqual(snap['awaiting']['items'], [])


    def test_an_smc_plan_flicker_never_cancels(self):
        self.o.source = 'auto_smc'; self.db.commit()
        with patch.object(scanners, 'smc_state', return_value={'opportunities': [
                {'symbol': 'NSE:GLENMARK-EQ', 'trade': None}]}):
            self.assertEqual(oe._expire_awaiting(self.db), 0)
        self.db.refresh(self.o)
        self.assertEqual(self.o.status, 'awaiting')

    def test_skip_never_overwrites_a_confirm_that_won(self):
        # Skip's request has read the ticket as awaiting (stale copy in its session); meanwhile a Confirm in another
        # session claimed it and sent it to the broker.
        s2 = sessionmaker(bind=self.db.get_bind(), autoflush=False, future=True)()
        s2.query(Order).filter_by(id=self.o.id).update({'status': 'pending', 'broker_order_id': 'X1'})
        s2.commit(); s2.close()
        r = asyncio.run(trading.skip_order(self.o.id, user=self.u, db=self.db))
        self.assertEqual(r.status_code, 409)
        self.db.expire_all()
        o = self.db.get(Order, self.o.id)
        self.assertEqual((o.status, o.broker_order_id), ('pending', 'X1'))

    def test_a_skip_on_a_ticket_with_a_long_note_is_still_remembered(self):
        # The note is cut at 255 characters: the SKIPPED marker appended to a full note must not be lost.
        self.o.note = 'x' * 255; self.db.commit()
        asyncio.run(trading.skip_order(self.o.id, user=self.u, db=self.db))
        self.db.expire_all()
        self.assertIn(('GLENMARK', 'LONG'), oe._declined_today(self.db, self.u, 'auto'))

    def test_a_withdrawal_on_a_ticket_with_a_long_note_is_still_remembered(self):
        self.o.note = 'x' * 255; self.db.commit()
        self.state = radar('CONFIRMED')
        oe._expire_awaiting(self.db)
        self.db.expire_all()
        self.assertEqual(self.db.get(Order, self.o.id).status, 'cancelled')
        self.assertIn(('GLENMARK', 'LONG'), oe._declined_today(self.db, self.u, 'auto'))


if __name__ == '__main__':
    unittest.main()
