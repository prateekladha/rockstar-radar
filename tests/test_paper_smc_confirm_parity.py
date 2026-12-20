"""Paper must mirror live at Confirm of an SMC semi ticket (owner 2026-12-19).

The live-price risk check (final review O1, `trading._confirm_risk_error`: an untouched SMC MARKET ticket is measured
at the live price so its risk never exceeds the per-trade limit) and the stale-ticket check (stop / target already
passed by the price) ran for LIVE tickets only; a PAPER SMC ticket was released to the sim fill without them, so paper
booked trades live would have refused. Since 2026-12-20 an untouched SMC ticket over the limit is placed at the largest
quantity that fits instead of being refused (paper and live alike)."""
import asyncio
import json
import unittest
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from radar.utils import IST
from server import order_engine as oe
from server.models import Base, Household, Order, Settings, User
from server.routers import trading

NOW = datetime(2026, 12, 16, 10, 36, tzinfo=IST)


class PaperSmcConfirmMirrorsLive(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='t@example.test', name='T', trading_mode='paper'); self.db.add(self.u)
        self.db.flush()
        self.db.add(Settings(user_id=self.u.id, data={'capital_inr': 500000, 'risk_pct': 1.0, 'smc_risk_pct': 0.5}))
        # sized to the SMC limit at its plan price: (100 - 98) x 1250 = 2,500 = 0.5% of 5,00,000
        self.o = Order(user_id=self.u.id, symbol='NSE:T0-EQ', side='LONG', qty=1250, entry=100.0, stop=98.0,
                       target=112.0, status='awaiting', mode='paper', source='auto_smc', order_type='market',
                       note='Auto SMC', created_at=datetime(2026, 12, 16, 5, 5))
        self.db.add(self.o); self.db.commit()
        for p in (patch('radar.utils.now_ist', return_value=NOW),
                  patch.object(oe, '_account_gate', return_value=(False, '', False)),
                  patch.object(oe, '_signal_still_valid', return_value=(True, '')),
                  patch.object(oe, '_trading_capital', return_value=500000.0),
                  patch.object(oe, '_effective_capital', side_effect=lambda db, u, c, sd, cfg: c)):
            p.start(); self.addCleanup(p.stop)

    def confirm(self, cmp_, smc_why=None):
        with patch.object(oe, '_price_map', return_value={'T0': cmp_} if cmp_ else {}), \
                patch.object(oe, '_smc_confirm_why', return_value=smc_why):
            r = asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db))
        self.db.refresh(self.o)
        return r

    def test_a_ticket_whose_price_moved_away_is_placed_at_the_quantity_that_fits(self):
        r = self.confirm(101.0)                                    # 3 x 1250 = 3,750 > 2,500 -> 833 x 3 = 2,499
        self.assertEqual((self.o.status, self.o.qty), ('pending', 833))
        self.assertLessEqual(833 * 3.0, 2500)
        self.assertIn('from 1250 to 833', r['notice'])
        self.assertIn('[qty 1250 -> 833', self.o.note)
        self.assertIn('[CONFIRMED]', self.o.note)

    def test_never_raised_and_no_notice_when_it_already_fits(self):
        r = self.confirm(99.0)                                     # closer to the stop: more would fit
        self.assertEqual(self.o.qty, 1250)
        self.assertNotIn('notice', r)

    def test_a_short_is_reduced_the_same_way(self):
        self.o.side, self.o.stop, self.o.target = 'SHORT', 102.0, 88.0; self.db.commit()
        self.confirm(99.5)                                         # 2.5 a share -> 1,000
        self.assertEqual((self.o.status, self.o.qty), ('pending', 1000))

    def test_an_edited_ticket_keeps_its_quantity_and_is_refused(self):
        self.o.note = 'Auto SMC [EDITED]'; self.db.commit()
        r = self.confirm(101.0)
        self.assertEqual(r.status_code, 400)
        self.assertIn('over your limit of ₹2,500', json.loads(r.body)['error'])
        self.assertEqual((self.o.status, self.o.qty), ('awaiting', 1250))

    def test_not_even_one_share_fits_is_refused(self):
        self.o.qty, self.o.stop = 1, 98.0; self.db.commit()
        with patch.object(oe, '_effective_capital', side_effect=lambda db, u, c, sd, cfg: 500.0):   # limit 2.50
            r = self.confirm(101.0)
        self.assertEqual(r.status_code, 400)
        self.assertEqual((self.o.status, self.o.qty), ('awaiting', 1))

    def test_a_refusal_by_a_later_check_leaves_the_ticket_as_it_was(self):
        r = self.confirm(101.0, smc_why='the net reward-to-risk is 1.80, below the minimum of 2')
        self.assertEqual(r.status_code, 409)
        self.assertEqual((self.o.status, self.o.qty, self.o.note), ('awaiting', 1250, 'Auto SMC'))

    def test_a_quantity_edited_meanwhile_is_never_overwritten(self):
        def edit(*a, **k):                                         # another tab saves 400 after the size check
            self.db.query(Order).filter(Order.id == self.o.id).update({'qty': 400}, synchronize_session=False)
            self.db.commit()
            return None
        with patch.object(oe, '_price_map', return_value={'T0': 101.0}), patch.object(oe, '_smc_confirm_why', side_effect=edit):
            # (the row this request holds still shows the quantity it checked)
            r = asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db))
        self.db.refresh(self.o)
        self.assertEqual(r.status_code, 409)
        self.assertIn('was changed while you confirmed', json.loads(r.body)['error'])
        self.assertEqual((self.o.status, self.o.qty), ('awaiting', 400))

    def test_a_full_book_found_at_the_claim_gives_the_quantity_back(self):
        st = self.db.query(Settings).first(); st.data = {**st.data, 'max_concurrent_positions': 1}
        self.db.add(Order(user_id=self.u.id, symbol='NSE:ZZ-EQ', side='LONG', qty=1, entry=1.0, stop=0.9, status='open',
                          mode='paper', source='auto_smc', sim=0))
        self.db.commit()
        r = self.confirm(101.0)
        self.assertEqual(r.status_code, 409)
        self.assertEqual((self.o.status, self.o.qty, self.o.note), ('awaiting', 1250, 'Auto SMC'))

    def test_random_prices_never_exceed_the_limit_and_one_more_share_would(self):
        import random
        rnd = random.Random(7)
        for _ in range(3000):
            stop = round(rnd.uniform(20, 5000), 2); ref = round(stop * (1 + rnd.uniform(0.0005, 0.06)), 2)
            o = Order(symbol='NSE:T0-EQ', side='LONG', qty=100000, entry=ref, stop=stop, order_type='market', source='auto_smc', note='')
            limit, fit = rnd.uniform(50, 9000), {}
            with patch.object(trading, '_risk_limit', return_value=(limit, 0.5, 1.0)), \
                    patch.object(oe, '_price_map', return_value={'T0': ref}):
                err = trading._confirm_risk_error(self.db, self.u, o, fit)
            per = abs(ref - stop)
            if err is None and fit:
                self.assertLessEqual(fit['qty'] * per, limit + 1e-5)
                self.assertGreater((fit['qty'] + 1) * per, limit)
            elif err is not None:
                self.assertGreater(per, limit)

    def live(self, cmp_, place, margin_calls=None):
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.db.commit()
        def margin(app, tok, *, symbol, qty, side):
            (margin_calls if margin_calls is not None else []).append(qty)
            return {'margin_total': qty * 20.0, 'margin_avail': 17000.0}      # 833 fits, 1250 does not
        with patch.object(oe, '_live_creds', return_value=('A', 'T')), \
                patch.object(oe, '_manual_positions', return_value={}), patch.object(oe, '_fyers_held', return_value={}), \
                patch('server.broker_orders.fetch_funds', return_value={}), \
                patch('server.broker_orders.fetch_order_margin', side_effect=margin), \
                patch('server.broker_orders.place_live_order', side_effect=place), \
                patch.object(trading, '_broker_cap_error', return_value=None):
            return self.confirm(cmp_)

    def test_live_sends_and_asks_margin_for_the_reduced_quantity(self):
        sent, asked = [], []
        r = self.live(101.0, lambda *a, **k: sent.append(k['qty']) or 'B1', asked)
        self.assertEqual((sent, asked), ([833], [833]))
        self.assertEqual((self.o.qty, self.o.status, self.o.broker_order_id), (833, 'pending', 'B1'))
        self.assertIn('from 1250 to 833', r['notice'])

    def moving(self, first, then, edited=False):
        """Live Confirm whose price moves from `first` to `then` while FYERS answers the margin call."""
        self.o.mode = 'live'; self.u.trading_mode = 'live'; self.o.target = 130.0
        if edited:
            self.o.note = 'Auto SMC [EDITED]'
        self.db.commit()
        px, sent, asked = {'T0': first}, [], []
        def margin(app, tok, *, symbol, qty, side):
            asked.append(qty); px['T0'] = then
            if then is None:
                px.clear()
            return {'margin_total': 1.0, 'margin_avail': 1e9}
        with patch.object(oe, '_live_creds', return_value=('A', 'T')), \
                patch.object(oe, '_manual_positions', return_value={}), patch.object(oe, '_fyers_held', return_value={}), \
                patch('server.broker_orders.fetch_funds', return_value={}), \
                patch('server.broker_orders.fetch_order_margin', side_effect=margin), \
                patch('server.broker_orders.place_live_order', side_effect=lambda *a, **k: sent.append(k['qty']) or 'B1'), \
                patch.object(trading, '_broker_cap_error', return_value=None), \
                patch.object(oe, '_price_map', side_effect=lambda *a, **k: dict(px)), \
                patch.object(oe, '_smc_confirm_why', return_value=None):
            r = asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db))
        self.db.refresh(self.o)
        return r, sent, asked

    def test_a_price_that_runs_during_the_broker_calls_never_exceeds_the_limit(self):
        for first, asked_for in ((100.0, 1250), (101.0, 833)):
            with self.subTest(first=first):
                r, sent, asked = self.moving(first, 102.0)         # 4 a share at the moment of sending
                self.assertEqual((sent, asked), ([625], [asked_for]))
                self.assertEqual(self.o.qty, 625)
                self.assertIn('from 1250 to 625', r['notice'])
                self.o.status, self.o.qty, self.o.note, self.o.broker_order_id = 'awaiting', 1250, 'Auto SMC', None
                self.db.commit()

    def test_a_price_that_comes_back_does_not_raise_the_quantity_again(self):
        _, sent, _ = self.moving(102.0, 100.0)                     # margin was asked for 625, so 625 is sent
        self.assertEqual(sent, [625])

    def test_a_price_that_runs_past_the_stop_during_the_broker_calls_is_refused(self):
        r, sent, _ = self.moving(100.0, 97.0)
        self.assertEqual((r.status_code, sent, self.o.status, self.o.qty), (409, [], 'awaiting', 1250))

    def test_a_price_that_cannot_be_read_any_more_is_refused(self):
        r, sent, _ = self.moving(100.0, None)
        self.assertEqual((r.status_code, sent, self.o.status, self.o.qty), (409, [], 'awaiting', 1250))
        self.assertIn('Try again in a moment', json.loads(r.body)['error'])

    def test_reward_to_risk_is_checked_on_the_final_price_too(self):
        # target 112: at 104 the net reward:risk is about 1.3 although 416 shares would be within the risk limit
        with patch.object(oe, '_smc_confirm_why', return_value=None), \
                patch.object(oe, '_price_map', side_effect=[{'T0': 101.0}] * 2 + [{'T0': 104.0}] * 9):
            r = asyncio.run(trading.confirm_order(self.o.id, user=self.u, db=self.db))
        self.db.refresh(self.o)
        self.assertEqual((r.status_code, self.o.status, self.o.qty), (409, 'awaiting', 1250))
        self.assertIn('reward-to-risk', json.loads(r.body)['error'])

    def test_an_edited_ticket_is_refused_when_the_price_runs_during_the_broker_calls(self):
        r, sent, _ = self.moving(100.0, 101.0, edited=True)
        self.assertEqual((r.status_code, sent, self.o.status, self.o.qty), (400, [], 'awaiting', 1250))

    def test_a_stop_edited_meanwhile_keeps_its_edited_mark(self):
        for px in (100.0, 101.0):                                  # without and with a reduction
            with self.subTest(px=px):
                self.o.status, self.o.stop, self.o.note = 'awaiting', 98.0, 'Auto SMC'; self.db.commit()
                # the edit lands between the last check and the claim
                real = trading._confirm_risk_error; calls = []
                def last(*a, **k):
                    r = real(*a, **k); calls.append(1)
                    if len(calls) == 2:
                        from sqlalchemy import text
                        self.db.execute(text("update orders set stop=97.5, note='Auto SMC [EDITED]'"))
                    return r
                with patch.object(trading, '_confirm_risk_error', side_effect=last):
                    r = self.confirm(px)
                self.assertEqual(r.status_code, 409)
                self.assertEqual((self.o.status, self.o.stop, self.o.qty), ('awaiting', 97.5, 1250))
                self.assertIn('[EDITED]', self.o.note)
                r = self.confirm(101.0)                            # the owner's ticket: refused, never reduced
                self.assertEqual((r.status_code, self.o.status, self.o.qty), (400, 'awaiting', 1250))

    def test_the_margin_figure_follows_the_quantity_and_comes_back_with_it(self):
        self.o.margin_used = 25000.0; self.db.commit()
        from server.broker_orders import OrderError
        def reject(*a, **k): raise OrderError('no')
        self.live(101.0, reject)
        self.assertEqual((self.o.qty, self.o.margin_used), (1250, 25000.0))
        self.live(101.0, lambda *a, **k: 'B1')
        self.assertEqual((self.o.qty, self.o.margin_used), (833, 16660.0))

    def test_live_rejection_gives_the_quantity_back(self):
        from server.broker_orders import OrderError
        def reject(*a, **k): raise OrderError('no')
        r = self.live(101.0, reject)
        self.assertEqual(r.status_code, 400)
        self.assertEqual((self.o.status, self.o.qty, self.o.note), ('awaiting', 1250, 'Auto SMC'))

    def test_live_lost_reply_keeps_the_reduced_quantity(self):
        from server.broker_orders import BrokerUncertain
        def lost(*a, **k): raise BrokerUncertain('timeout')
        r = self.live(101.0, lost)
        self.assertEqual((self.o.status, self.o.qty), ('pending', 833))   # what may be working at FYERS
        self.assertIn('[LIVE UNCONFIRMED]', self.o.note)
        self.assertIn('notice', r)

    def test_an_unchanged_price_paper_smc_ticket_is_placed(self):
        r = self.confirm(100.0)
        self.assertFalse(hasattr(r, 'status_code'))
        self.assertEqual(self.o.status, 'pending')
        self.assertIn('[CONFIRMED]', self.o.note)

    def test_no_live_price_an_untouched_paper_smc_ticket_uses_its_plan_price_like_live(self):
        r = self.confirm(None)
        self.assertFalse(hasattr(r, 'status_code'))
        self.assertEqual(self.o.status, 'pending')

    def test_a_paper_smc_ticket_past_its_stop_is_refused_as_stale_like_live(self):
        # Live refuses this in _revalidate_live_confirm even with the SMC R:R re-check switched off.
        r = self.confirm(97.5)
        self.assertEqual(r.status_code, 409)
        self.assertIn('Stale signal', json.loads(r.body)['error'])
        self.assertEqual(self.o.status, 'awaiting')

    def test_the_paper_and_live_refusals_are_the_same(self):
        self.o.note = 'Auto SMC [EDITED]'; self.db.commit()
        r_paper = self.confirm(101.0)
        self.o.mode = 'live'; self.db.commit()
        with patch.object(oe, '_live_creds', return_value=('A', 'T')), \
                patch.object(oe, '_manual_positions', return_value={}), patch.object(oe, '_fyers_held', return_value={}), \
                patch('server.broker_orders.fetch_funds', return_value={}), \
                patch('server.broker_orders.fetch_order_margin', return_value={'margin_total': 0.0, 'margin_avail': 1e9}), \
                patch.object(trading, '_broker_cap_error', return_value=None):
            r_live = self.confirm(101.0)
        self.assertEqual((r_paper.status_code, r_paper.body), (r_live.status_code, r_live.body))

    def test_a_paper_orb_ticket_is_not_affected(self):
        self.o.source = 'auto'; self.o.order_type = 'limit'; self.o.entry = 100.0; self.db.commit()
        with patch.object(oe, '_orb_entry_cutoff_on', return_value=False), \
                patch.object(oe, '_in_no_entry_window', return_value=False):
            r = self.confirm(101.0)
        self.assertFalse(hasattr(r, 'status_code'))
        self.assertEqual(self.o.status, 'pending')


if __name__ == '__main__':
    unittest.main()
