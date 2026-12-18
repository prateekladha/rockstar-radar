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


class EditAwaitingTicketTest(SignalWithdrawnTest):
    """Owner 2026-12-18: quantity and stop of a ticket awaiting Confirm can be edited (fixture: LONG 3 @ 3115.45,
    stop 3057.57 -> risk 173.64; risk limit here = 0.1% of 10,00,000 = 1,000)."""
    def edit(self, field, value, cmp_=None, capital=1000000.0):
        from unittest.mock import Mock
        req = Mock()
        async def body():
            return {field: value}
        req.json = body
        fn = trading.update_qty if field == 'qty' else trading.update_stop
        with patch.object(oe, '_price_map', return_value=({'GLENMARK': cmp_} if cmp_ else {})), \
             patch.object(oe, '_trading_capital', return_value=capital), \
             patch.object(oe, '_effective_capital', side_effect=lambda db, u, c, sd, cfg: c):
            r = asyncio.run(fn(self.o.id, req, user=self.u, db=self.db))
        self.db.refresh(self.o)
        return (r.status_code, json.loads(r.body)['error']) if hasattr(r, 'status_code') else (200, r)

    def test_quantity_can_be_raised_up_to_the_risk_limit_and_no_further(self):
        self.o.margin_used = 300.0; self.db.commit()
        code, out = self.edit('qty', 10)                        # 578.80 at risk
        self.assertEqual((code, out['qty'], out['status']), (200, 10, 'awaiting'))
        self.assertEqual(self.o.margin_used, 1000.0)            # the prepared margin follows the size
        code, msg = self.edit('qty', 20)                        # 1,157.60: over the 1,000 limit
        self.assertEqual(code, 400); self.assertIn('₹1,158', msg); self.assertIn('₹1,000', msg)
        self.assertEqual(self.o.qty, 10)
        self.assertEqual(self.edit('qty', 0)[0], 400)

    def test_the_stop_can_be_widened_within_the_limit_and_never_through_the_price(self):
        code, out = self.edit('stop', 3000.0, cmp_=3100.0)      # 346.35 at risk
        self.assertEqual((code, out['stop']), (200, 3000.0))
        code, msg = self.edit('stop', 2700.0)                   # 1,246.35
        self.assertEqual(code, 400); self.assertIn('over your limit', msg)
        code, msg = self.edit('stop', 3060.0, cmp_=3050.0)      # the price is already below that stop
        self.assertEqual(code, 400); self.assertIn('already through that stop', msg)
        code, msg = self.edit('stop', 3200.0)                   # the wrong side of the entry
        self.assertEqual(code, 400); self.assertIn('below', msg)
        self.assertEqual(self.o.stop, 3000.0)

    def test_a_ticket_can_always_be_made_smaller_or_tighter(self):
        self.assertEqual(self.edit('qty', 4, capital=None)[0], 409)          # the limit is unknown: no increase
        self.assertEqual(self.edit('qty', 2, capital=None)[0], 200)
        self.assertEqual(self.edit('stop', 3100.0, capital=None)[0], 200)
        self.assertEqual((self.o.qty, self.o.stop), (2, 3100.0))

    def test_only_awaiting_working_or_open_rows_can_be_edited(self):
        self.o.status = 'cancelled'; self.db.commit()
        self.assertEqual(self.edit('qty', 2)[0], 400)
        self.assertEqual(self.edit('stop', 3100.0)[0], 400)

    def test_an_edit_that_lost_the_race_to_confirm_changes_nothing(self):
        # Confirm on the other web pod claimed the ticket (and sent the old size to the broker) after this request
        # read it as awaiting: the edit must not be written.
        self.db.query(Order).filter(Order.id == self.o.id).update({'status': 'pending'}, synchronize_session=False)
        self.db.commit()                                   # the ORM object in this "request" still says awaiting
        r = trading._write_ticket(self.db, self.o, {'qty': 9})
        self.assertEqual(r.status_code, 409); self.assertIn('was not', json.loads(r.body)['error'])
        self.assertEqual((self.o.qty, self.o.status), (3, 'pending'))

    def test_confirm_never_fires_values_edited_after_it_checked_them(self):
        def other_pod_edits(*a, **k):                      # lands between Confirm's read and its claim
            self.db.query(Order).filter(Order.id == self.o.id).update({'qty': 9}, synchronize_session=False)
            return (False, '', False)
        with patch.object(oe, '_account_gate', side_effect=other_pod_edits), patch.object(oe, '_price_map', return_value={}):
            r = asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db))
        self.assertEqual(r.status_code, 409); self.assertIn('changed while you confirmed', json.loads(r.body)['error'])
        self.db.refresh(self.o)
        self.assertEqual((self.o.status, self.o.qty), ('awaiting', 9))          # handed back, nothing fired
        with patch.object(oe, '_account_gate', return_value=(False, '', False)), patch.object(oe, '_price_map', return_value={}):
            r = asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db))
        self.assertFalse(hasattr(r, 'status_code') and r.status_code >= 400)
        self.db.refresh(self.o)
        self.assertIn(self.o.status, ('pending', 'open')); self.assertEqual(self.o.qty, 9)

    def test_an_smc_ticket_keeps_the_smaller_smc_limit_and_the_size_cap_applies(self):
        self.o.source = 'auto_smc'; self.db.commit()
        with patch.object(oe, '_smc_risk_pct', return_value=0.05):             # 500 on 10,00,000
            code, msg = self.edit('qty', 10)                                   # 578.80
        self.assertEqual(code, 400); self.assertIn('for SMC trades', msg)
        self.o.source = 'auto'; self.db.commit()
        code, msg = self.edit('qty', 10, capital=20000.0)                      # 31,154 of shares on 20,000 capital
        self.assertEqual(code, 400); self.assertIn('larger than one position may be', msg)

    def test_a_short_ticket_mirrors_the_rules(self):
        self.o.side, self.o.entry, self.o.stop, self.o.qty = 'SHORT', 25080.42, 25312.65, 7      # FORCEMOT: 1,625.61
        self.db.commit()
        code, msg = self.edit('stop', 25490.0, cmp_=25215.0, capital=2000000.0)      # 2,867.06 against a 2,000 limit
        self.assertEqual(code, 400); self.assertIn('₹2,867', msg)
        self.assertEqual(self.edit('qty', 4, capital=2000000.0)[0], 200)             # smaller first...
        self.assertEqual(self.edit('stop', 25490.0, cmp_=25215.0, capital=2000000.0)[0], 200)   # ...then 1,638.32 fits
        code, msg = self.edit('stop', 25200.0, cmp_=25215.0, capital=2000000.0)      # a short's stop below the price
        self.assertEqual(code, 400); self.assertIn('already through that stop', msg)
        self.assertEqual((self.o.qty, self.o.stop), (4, 25490.0))


if __name__ == '__main__':
    unittest.main()
