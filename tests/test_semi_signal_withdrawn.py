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

    def entry(self, body, cmp_=None, capital=1000000.0):
        from unittest.mock import Mock
        req = Mock()
        async def b():
            return body
        req.json = b
        with patch.object(oe, '_price_map', return_value=({'GLENMARK': cmp_} if cmp_ else {})), \
             patch.object(oe, '_trading_capital', return_value=capital), \
             patch.object(oe, '_effective_capital', side_effect=lambda db, u, c, sd, cfg: c):
            r = asyncio.run(trading.update_entry(self.o.id, req, user=self.u, db=self.db))
        self.db.refresh(self.o)
        return (r.status_code, json.loads(r.body)['error']) if hasattr(r, 'status_code') else (200, r)

    # LEGACY ORB rules (orb_entry_limit_at_level=false): these switch an ORB ticket to a MARKET order, which the
    # 2026-12-19 rules refuse (tests/test_orb_true_retest.py::test_orb_ticket_cannot_be_switched_to_market)
    @patch.object(oe, '_orb_limit_rules', return_value=False)
    def test_setting_your_own_entry_makes_the_ticket_a_limit_order(self, _legacy):
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.db.commit()
        # Owner 2026-12-18: "i understood from the chart what is the right entry ... but i cant fill during confirm".
        self.assertEqual(self.o.order_type, 'market')
        code, out = self.entry({'entry': 3100.0}, cmp_=3118.0)
        self.assertEqual((code, out['entry'], out['order_type'], out['status']), (200, 3100.0, 'limit', 'awaiting'))
        code, msg = self.entry({'entry': 3050.0})                      # a LONG entry below its stop
        self.assertEqual(code, 400); self.assertIn('above the stop', msg)
        code, msg = self.entry({'entry': 3500.0})                      # 3 x (3500 - 3057.57) = 1,327 > the 1,000 limit
        self.assertEqual(code, 400); self.assertIn('over your limit', msg)
        self.assertEqual((self.o.entry, self.o.order_type), (3100.0, 'limit'))
        code, msg = self.entry({'market': True})                       # back to market needs a live price
        self.assertEqual(code, 409); self.assertIn('no live price', msg)
        code, out = self.entry({'market': True}, cmp_=3118.0)          # 3 x (3118 - 3057.57) = 181: fits
        self.assertEqual((code, out['order_type'], out['entry']), (200, 'market', 3118.0))

    # LEGACY ORB rules (orb_entry_limit_at_level=false): these switch an ORB ticket to a MARKET order, which the
    # 2026-12-19 rules refuse (tests/test_orb_true_retest.py::test_orb_ticket_cannot_be_switched_to_market)
    @patch.object(oe, '_orb_limit_rules', return_value=False)
    def test_a_limit_ticket_cannot_be_enlarged_and_then_fired_at_the_market(self, _legacy):
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.db.commit()
        # Review finding: LMT just above the stop -> tiny risk per share -> a huge quantity fits the limit -> "MKT".
        self.assertEqual(self.entry({'entry': 3060.0}, cmp_=3118.0)[0], 200)         # 2.43 a share
        self.assertEqual(self.edit('qty', 300, cmp_=3118.0, capital=1500000.0)[0], 200)   # 729 at the limit price
        code, msg = self.entry({'market': True}, cmp_=3118.0, capital=1500000.0)     # 300 x 60.43 = 18,129 at the market
        self.assertEqual(code, 400); self.assertIn('over your limit', msg)
        self.assertEqual((self.o.order_type, self.o.qty), ('limit', 300))

    def test_a_working_order_keeps_the_risk_ceiling_and_cannot_be_edited_while_confirming(self):
        self.o.status, self.o.order_type = 'pending', 'limit'; self.db.commit()      # paper working order
        code, msg = self.edit('qty', 20)                                             # 1,157.60 > 1,000
        self.assertEqual(code, 400); self.assertIn('over your limit', msg)
        code, msg = self.edit('stop', 2700.0)
        self.assertEqual(code, 400)
        self.o.margin_used = 300.0; self.db.commit()
        self.assertEqual(self.edit('qty', 6)[0], 200); self.assertEqual(self.o.margin_used, 600.0)
        self.o.mode = 'live'; self.o.broker_order_id = None; self.db.commit()        # Confirm in flight / unacknowledged
        code, msg = self.edit('qty', 2)
        self.assertEqual(code, 409); self.assertIn('still being confirmed', msg); self.assertEqual(self.o.qty, 6)

    def test_the_row_follows_the_size_fyers_actually_filled(self):
        self.o.mode, self.o.status, self.o.margin_used = 'live', 'pending', 300.0
        self.assertTrue(oe._resolve_entry(self.o, {'status': 'filled', 'filled_qty': 9, 'traded_price': 3110.0}))
        self.assertEqual((self.o.status, self.o.qty, self.o.margin_used), ('open', 9, 900.0))
        self.assertIn('FILLED 9, ROW SAID 3', self.o.note)
        self.o.status, self.o.note = 'pending', ''
        self.assertTrue(oe._resolve_entry(self.o, {'status': 'filled', 'filled_qty': 9, 'traded_price': 3110.0}))
        self.assertEqual(self.o.note, '')                                            # the usual case: nothing noted
        self.o.status = 'pending'
        oe._resolve_entry(self.o, {'status': 'filled', 'traded_price': 3110.0})      # no size in the record: row kept
        self.assertEqual(self.o.qty, 9)

    def confirm_live(self, cmp_=None, capital=1000000.0):
        sent = []
        with patch.object(oe, '_account_gate', return_value=(False, '', False)), \
             patch.object(oe, '_price_map', return_value=({'GLENMARK': cmp_} if cmp_ else {})), \
             patch.object(oe, '_live_creds', return_value=('A', 'T')), patch.object(oe, '_manual_positions', return_value={}), \
             patch.object(oe, '_fyers_held', return_value={}), \
             patch.object(oe, '_trading_capital', return_value=capital), \
             patch.object(oe, '_effective_capital', side_effect=lambda db, u, c, sd, cfg: c), \
             patch.object(trading, '_revalidate_live_confirm', return_value=None), \
             patch('server.broker_orders.place_live_order', side_effect=lambda *a, **k: sent.append(k) or 'OID9'):
            r = asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db))
        self.db.refresh(self.o)
        return r, sent

    # LEGACY ORB rules (orb_entry_limit_at_level=false): these switch an ORB ticket to a MARKET order, which the
    # 2026-12-19 rules refuse (tests/test_orb_true_retest.py::test_orb_ticket_cannot_be_switched_to_market)
    @patch.object(oe, '_orb_limit_rules', return_value=False)
    def test_confirm_measures_an_edited_ticket_at_the_price_it_fills_at(self, _legacy):
        # Third review: [market toggle | limit next to the stop] -> huge quantity -> price comes back -> Confirm.
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.db.commit()         # LONG 3 @ 3115.45, stop 3057.57
        self.assertEqual(self.entry({'entry': 3060.0}, cmp_=3060.5)[0], 200)         # LMT a hair above the stop
        self.assertEqual(self.edit('qty', 320, cmp_=3060.5, capital=4000000.0)[0], 200)   # 2.43 x 320 = 778 at the limit
        code, _ = self.entry({'market': True}, cmp_=3060.0, capital=4000000.0)       # still tiny at this price
        self.assertEqual(code, 200)
        self.assertIn('[EDITED]', self.o.note)
        r, sent = self.confirm_live(cmp_=3115.45, capital=4000000.0)                 # 57.88 x 320 = 18,522 > 4,000
        self.assertEqual(r.status_code, 400); self.assertIn('18,522', json.loads(r.body)['error'])
        self.assertEqual((sent, self.o.status), ([], 'awaiting'))                    # nothing was sent
        self.assertEqual(self.edit('qty', 60, cmp_=3115.45, capital=4000000.0)[0], 200)   # 3,473: fits
        r, sent = self.confirm_live(cmp_=3115.45, capital=4000000.0)
        self.assertFalse(hasattr(r, 'status_code'), getattr(r, 'body', b''))
        self.assertEqual((sent[0]['qty'], sent[0]['order_type']), (60, 'market'))

    def test_an_edited_market_ticket_is_never_fired_without_a_live_price(self):
        # Fourth review: with no price the check fell back to the row's entry - possibly a price next to the stop.
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.db.commit()
        self.assertEqual(self.edit('stop', 3113.0, capital=4000000.0)[0], 200)       # no price: checked against entry only
        self.assertEqual(self.edit('qty', 320, capital=4000000.0)[0], 200)           # 2.45 x 320 = 784
        r, sent = self.confirm_live(cmp_=None, capital=4000000.0)
        self.assertEqual(r.status_code, 409); self.assertIn('no live price', json.loads(r.body)['error'])
        self.assertEqual((sent, self.o.status), ([], 'awaiting'))
        r, sent = self.confirm_live(cmp_=3170.0, capital=4000000.0)                  # 57 x 320 = 18,240
        self.assertEqual(r.status_code, 400); self.assertEqual(sent, [])
        self.assertEqual(self.entry({'entry': 3115.45}, cmp_=3170.0, capital=4000000.0)[0], 200)   # as a limit: 784
        r, sent = self.confirm_live(cmp_=None, capital=4000000.0)                    # a limit needs no live price
        self.assertFalse(hasattr(r, 'status_code'), getattr(r, 'body', b''))
        self.assertEqual((sent[0]['order_type'], sent[0]['qty']), ('limit', 320))

    def test_the_edited_marker_survives_a_long_note(self):
        self.o.note = 'x' * 255; self.db.commit()
        self.assertEqual(self.edit('qty', 2)[0], 200)
        self.assertTrue(self.o.note.endswith('[EDITED]')); self.assertEqual(len(self.o.note), 255)

    def test_an_untouched_engine_ticket_is_not_measured_again_at_confirm(self):
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.o.qty = 17; self.db.commit()   # 984 at its level
        r, sent = self.confirm_live(cmp_=3140.0)                                     # drifted: 1,401 at the price
        self.assertFalse(hasattr(r, 'status_code'), getattr(r, 'body', b''))        # as before this change
        self.assertEqual(len(sent), 1)

    def test_small_guards(self):
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.db.commit()
        code, out = self.entry({'market': True}, cmp_=3060.0)                        # already market: nothing changes
        self.assertEqual((code, out['entry'], out['order_type']), (200, 3115.45, 'market'))
        self.assertNotIn('[EDITED]', self.o.note or '')
        with patch('server.broker_orders._tick', side_effect=lambda p, sym=None: round(round(p / 0.05) * 0.05, 2)):
            code, msg = self.entry({'entry': 3057.58})                               # rounds to 3057.60: above the stop
            self.assertEqual(code, 200); self.assertEqual(self.o.entry, 3057.6)
            self.o.stop = 3057.59; self.db.commit()
            code, msg = self.entry({'entry': 3057.6})
            self.assertEqual(code, 200)
            code, msg = self.entry({'entry': 3057.61})                               # rounds DOWN to 3057.60 > 3057.59: ok
            self.assertEqual(code, 200)
        self.o.stop = None; self.db.commit()
        code, msg = self.edit('qty', 50)
        self.assertEqual(code, 400); self.assertIn('no stop', msg)
        self.assertEqual(self.edit('qty', 2)[0], 200)

    def test_confirm_places_the_limit_order_at_your_price(self):
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.db.commit()
        self.assertEqual(self.entry({'entry': 3100.0})[0], 200)
        r, sent = self.confirm_live()
        self.assertFalse(hasattr(r, 'status_code'), getattr(r, 'body', b''))
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0]['order_type'], sent[0]['entry'], sent[0]['qty'], sent[0]['stop']), ('limit', 3100.0, 3, 3057.57))
        self.db.refresh(self.o)
        self.assertEqual((self.o.status, self.o.broker_order_id, self.o.order_type), ('pending', 'OID9', 'limit'))

    def test_a_live_working_order_is_changed_at_fyers_before_the_row(self):
        from server.broker_orders import OrderError
        self.o.mode, self.o.status, self.o.order_type, self.o.broker_order_id = 'live', 'pending', 'limit', 'OID9'
        self.db.commit()
        calls = []
        def run(fn, body, **mod):
            from unittest.mock import Mock
            req = Mock()
            async def b():
                return body
            req.json = b
            with patch.object(trading, '_live_creds', return_value=('A', 'T')), \
                 patch('server.broker_orders.modify_live_order', side_effect=mod.get('fail') or (lambda *a, **k: calls.append((a, k)))):
                r = asyncio.run(fn(self.o.id, req, user=self.u, db=self.db))
            self.db.refresh(self.o)
            return r.status_code if hasattr(r, 'status_code') else 200
        self.assertEqual(run(trading.update_qty, {'qty': 5}), 200)
        self.assertEqual((calls[-1][0][2], calls[-1][1]['qty'], calls[-1][1]['order_type'], self.o.qty), ('OID9', 5, 1, 5))
        self.assertEqual(run(trading.update_entry, {'entry': 3090.0}), 200)
        self.assertEqual((calls[-1][1]['limit_price'], self.o.entry), (3090.0, 3090.0))
        def boom(*a, **k):
            raise OrderError('rejected')
        self.assertEqual(run(trading.update_qty, {'qty': 9}, fail=boom), 400)        # FYERS refused: the row keeps 5
        self.assertEqual(self.o.qty, 5)
        self.o.order_type = 'market'; self.db.commit()                               # a market order is never editable
        n = len(calls)
        self.assertEqual(run(trading.update_qty, {'qty': 2}), 400)
        self.assertEqual((len(calls), self.o.qty), (n, 5))
        self.o.mode, self.o.order_type = 'paper', 'limit'; self.db.commit()          # paper: no broker call
        self.assertEqual(run(trading.update_qty, {'qty': 2}), 200)
        self.assertEqual((len(calls), self.o.qty), (n, 2))

    def test_a_short_ticket_mirrors_the_rules(self):
        self.o.side, self.o.entry, self.o.stop, self.o.qty = 'SHORT', 25080.42, 25312.65, 7      # FORCEMOT: 1,625.61
        self.db.commit()
        code, msg = self.edit('stop', 25490.0, cmp_=25215.0, capital=2000000.0)      # 409.58 x 7 = 2,867 > 2,000
        self.assertEqual(code, 400); self.assertIn('₹2,867', msg)
        self.assertEqual(self.edit('qty', 4, capital=2000000.0)[0], 200)             # smaller first...
        self.assertEqual(self.edit('stop', 25490.0, cmp_=25215.0, capital=2000000.0)[0], 200)   # ...then 1,638.32 fits
        code, msg = self.edit('stop', 25200.0, cmp_=25215.0, capital=2000000.0)      # a short's stop below the price
        self.assertEqual(code, 400); self.assertIn('already through that stop', msg)
        self.assertEqual((self.o.qty, self.o.stop), (4, 25490.0))

    def test_a_live_market_ticket_is_measured_from_the_worse_of_price_and_signal_level(self):
        # Verification finding: sized while the price sat next to the stop, fired after it came back -> 15x the limit.
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.db.commit()         # LONG 3 @ 3115.45, stop 3057.57
        code, msg = self.edit('qty', 300, cmp_=3060.0)           # 2.43 a share at the price, 57.88 at the level
        self.assertEqual(code, 400); self.assertIn('over your limit', msg)
        self.assertEqual(self.edit('qty', 10, cmp_=3150.0)[0], 200)                  # 92.43 x 10 = 924 at the price
        code, msg = self.edit('qty', 11, cmp_=3150.0)            # 1,017 at the price (636 at the level): the worse counts
        self.assertEqual(code, 400)
        self.assertEqual(self.edit('qty', 5, cmp_=3150.0)[0], 200)                   # smaller: always allowed
        self.assertEqual(self.o.qty, 5)

    def test_a_paper_ticket_is_measured_from_its_entry_where_it_fills(self):
        self.assertEqual(self.edit('qty', 17, cmp_=3060.0)[0], 200)                  # 57.88 x 17 = 984: the price is ignored
        code, msg = self.edit('qty', 18, cmp_=3060.0)                                # 1,042
        self.assertEqual(code, 400)
        code, msg = self.entry({'market': True}, cmp_=3118.0)                        # paper has no market order
        self.assertEqual(code, 400); self.assertIn('paper ticket', msg)

    def test_without_a_risk_rule_edits_are_not_blocked(self):
        from server.models import Settings
        self.db.query(Settings).filter_by(user_id=self.u.id).update({'data': {'capital_inr': 1000000, 'risk_pct': 0}})
        self.db.commit(); self.db.refresh(self.u)
        with patch('radar.utils.load_config', return_value={'risk_pct': 0}):
            self.assertEqual(self.edit('qty', 50)[0], 200)


if __name__ == '__main__':
    unittest.main()
