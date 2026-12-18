"""The new-order form's suggested stop: the platform's default-stop rule (0.5 x daily ATR, 1% fallback)."""
import json
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from server.db import Base
from server.models import SwingBars, User
from server.routers import trading as tr


class StopSuggestionTest(unittest.TestCase):
    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.commit()

    def test_atr_known_long_and_short(self):
        bars = [[f'2026-11-{d:02d}', 100.0, 102.0, 98.0, 100.0, 1000] for d in range(1, 16)]   # TR 4 -> ATR 4%
        self.db.add(SwingBars(symbol='NSE:ABC-EQ', bars=json.dumps(bars))); self.db.commit()
        r = tr.stop_suggestion('ABC', 'LONG', 200.0, self.user, self.db)
        self.assertEqual(r['pct'], 2.0)
        self.assertAlmostEqual(r['stop'], 196.0, places=2)
        r = tr.stop_suggestion('NSE:ABC-EQ', 'SHORT', 200.0, self.user, self.db)
        self.assertAlmostEqual(r['stop'], 204.0, places=2)

    def test_atr_unknown_falls_back_to_one_percent(self):
        r = tr.stop_suggestion('XYZ', 'LONG', 500.0, self.user, self.db)
        self.assertEqual(r['pct'], 1.0)
        self.assertIsNone(r['atr_pct'])
        self.assertAlmostEqual(r['stop'], 495.0, places=2)

    def test_no_entry_gives_the_percent_only(self):
        r = tr.stop_suggestion('XYZ', 'LONG', None, self.user, self.db)
        self.assertNotIn('stop', r)
        self.assertEqual(r['pct'], 1.0)


if __name__ == '__main__':
    unittest.main()


class WrongSideRefusedTest(unittest.TestCase):
    """The order route refuses a stop or target on the wrong side of the entry (the form blocks it too)."""

    def setUp(self):
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, future=True)()
        self.user = User(email='u@x', name='U', trading_mode='paper', household_id=1)
        self.db.add(self.user); self.db.commit()

    def _post(self, **body):
        import asyncio
        from unittest.mock import AsyncMock, Mock
        req = Mock(); req.json = AsyncMock(return_value={'symbol': 'NSE:X-EQ', 'qty': 1, **body})
        return asyncio.run(tr.place_order(req, self.user, self.db))

    def _err(self, r):
        return json.loads(r.body)['error'] if getattr(r, 'status_code', 200) == 400 else None

    def test_long_with_stop_above_entry_is_refused(self):
        self.assertIn('stop must be below', self._err(self._post(side='LONG', entry=1000, stop=1005)) or '')

    def test_short_with_a_longs_stop_is_refused(self):
        self.assertIn('stop must be above', self._err(self._post(side='SHORT', entry=1000, stop=991)) or '')

    def test_target_on_the_wrong_side_is_refused(self):
        self.assertIn('target must be above', self._err(self._post(side='LONG', entry=1000, stop=990, target=995)) or '')


class IntradayMarginForManualOrdersTest(__import__('unittest').TestCase):
    """Owner's case 2026-12-18: a manual intraday sell of 7 FORCEMOT (~₹1.76 lakh of shares) was refused as if it
    needed its full value in cash, like a delivery order. An intraday order needs FYERS's intraday margin."""
    def check(self, margin, balance=60000.0, qty=7, entry=25215.0):
        from unittest.mock import patch
        from server.routers import trading
        with patch('server.broker_orders.fetch_order_margin', **margin) as fm:
            out = trading._intraday_shortfall('A', 'T', 'FORCEMOT', 'SHORT', qty, entry, balance)
        return out, fm

    def test_an_order_that_fits_its_intraday_margin_is_allowed_although_its_full_value_exceeds_the_balance(self):
        out, fm = self.check({'return_value': {'margin_total': 35301.0, 'margin_avail': 60000.0}})
        self.assertIsNone(out)
        kw = fm.call_args.kwargs
        self.assertEqual((kw['symbol'], kw['qty'], kw['side']), ('NSE:FORCEMOT-EQ', 7, 'SHORT'))
        self.assertNotIn('product', kw)                       # the calculator's default: INTRADAY

    def test_an_order_over_the_available_margin_is_refused_with_both_figures(self):
        out, _ = self.check({'return_value': {'margin_total': 70000.0, 'margin_avail': 60000.0}})
        self.assertIn('₹70,000', out); self.assertIn('₹60,000', out); self.assertIn('intraday', out)

    def test_when_the_margin_cannot_be_read_the_full_value_check_still_applies(self):
        from server.broker_orders import OrderError
        out, _ = self.check({'side_effect': OrderError('down')})
        self.assertIn('could not be read', out)
        out, _ = self.check({'side_effect': OrderError('down')}, balance=500000.0)
        self.assertIsNone(out)
        out, _ = self.check({'return_value': {'margin_total': 0, 'margin_avail': 0}})      # an empty answer is no answer
        self.assertIn('could not be read', out)


class BrokerCapitalCapTest(__import__('unittest').TestCase):
    """Owner 2026-12-18: the manual order form obeys the "share of FYERS balance usable" cap, as Confirm does."""
    def setUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from server.models import Base, Household, Order, User
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, autoflush=False, future=True)()
        h = Household(name='h'); self.db.add(h); self.db.flush()
        self.u = User(household_id=h.id, email='c@example.test', name='C', trading_mode='live'); self.db.add(self.u); self.db.flush()
        mk = lambda **k: self.db.add(Order(**{'user_id': self.u.id, 'symbol': 'AAA', 'side': 'LONG', 'qty': 1, 'entry': 100.0,
                                              'stop': 99.0, 'status': 'open', 'mode': 'live', 'source': 'auto',
                                              'margin_used': 3000.0, **k}))
        mk(); mk(symbol='BBB', source='auto_smc', status='pending', margin_used=1000.0)
        mk(symbol='CCC', status='closed', margin_used=9000.0); mk(symbol='DDD', mode='paper', margin_used=9000.0)
        self.db.commit()

    def cap(self, pct, need, funds=100000.0):
        from server.routers import trading
        return trading._broker_cap_error(self.db, self.u, {'max_broker_capital_pct': pct}, funds, need, 'ADVICE.')

    def test_no_cap_at_100_percent_or_a_bad_value(self):
        self.assertIsNone(self.cap(100, 10**9)); self.assertIsNone(self.cap(None, 10**9)); self.assertIsNone(self.cap('x', 10**9))

    def test_open_and_pending_live_auto_margin_counts_towards_the_cap(self):
        self.assertIsNone(self.cap(10, 6000.0))                      # 4,000 in use + 6,000 = the 10,000 cap exactly
        msg = self.cap(10, 6000.01)
        self.assertIn('10% broker-capital cap', msg); self.assertIn('₹4,000', msg); self.assertIn('ADVICE.', msg)

    def test_the_form_uses_the_margin_and_falls_back_to_the_full_value(self):
        from unittest.mock import patch
        from server.broker_orders import OrderError
        from server.routers import trading
        def need(**margin):
            out = {}
            with patch('server.broker_orders.fetch_order_margin', **margin) as fm:
                trading._intraday_shortfall('A', 'T', 'FORCEMOT', 'SHORT', 7, 25215.0, 10**9, out)
            self.assertEqual(fm.call_count, 1)                     # one broker call serves both checks
            return out['need']
        self.assertEqual(need(return_value={'margin_total': 35301.0, 'margin_avail': 1.0}), 35301.0)
        for bad in ({'side_effect': OrderError('down')}, {'return_value': {'margin_total': 0, 'margin_avail': 0}},
                    {'return_value': {}}):
            self.assertEqual(need(**bad), 7 * 25215.0)

    def test_manual_orders_from_the_form_count_towards_the_cap(self):
        # Owner 2026-12-18: three manual orders of 40% each must not each pass a 50% cap on their own.
        from server import order_engine as oe
        from server.models import Order
        self.assertEqual(oe.committed_margin(self.db, self.u), 4000.0 + 9000.0)        # every mode (the engine's sum)
        self.assertEqual(oe.committed_margin(self.db, self.u, 'live'), 4000.0)
        self.assertEqual(oe.committed_margin(self.db, self.u, 'paper'), 9000.0)
        self.assertIsNone(self.cap(50, 40000.0))                                       # first manual order: fits
        self.db.add(Order(user_id=self.u.id, symbol='M1', side='LONG', qty=1, entry=100.0, stop=99.0, status='pending',
                          mode='live', source='manual', margin_used=40000.0))
        self.db.add(Order(user_id=self.u.id, symbol='FY', side='LONG', qty=1, entry=100.0, stop=99.0, status='open',
                          mode='live', source='fyers'))                                # taken over: no figure, counts 0
        self.db.commit()
        self.assertEqual(oe.committed_margin(self.db, self.u, 'live'), 44000.0)
        self.assertIn('₹44,000', self.cap(50, 40000.0))                                # the second one is refused
        self.db.query(Order).filter_by(symbol='M1').update({'status': 'closed'}); self.db.commit()
        self.assertIsNone(self.cap(50, 40000.0))                                       # closed: its margin is free again

    def test_the_form_records_the_margin_on_the_live_row_only_when_fyers_gave_one(self):
        import inspect
        from unittest.mock import patch
        from server.broker_orders import OrderError
        from server.routers import trading
        out = {}
        with patch('server.broker_orders.fetch_order_margin', return_value={'margin_total': 35301.0, 'margin_avail': 9e9}):
            trading._intraday_shortfall('A', 'T', 'X', 'LONG', 7, 100.0, 9e9, out)
        self.assertEqual(out['margin'], 35301.0)
        with patch('server.broker_orders.fetch_order_margin', side_effect=OrderError('down')):
            trading._intraday_shortfall('A', 'T', 'X', 'LONG', 7, 100.0, 9e9, out)
        self.assertIsNone(out['margin'])                           # a guess is never stored as blocked margin
        self.assertIn("margin_used=(blocks.get('margin') if mode == 'live' else None)", inspect.getsource(trading.place_order))

    def test_place_order_applies_the_cap_after_the_margin_check(self):
        import inspect
        from server.routers import trading
        src = inspect.getsource(trading.place_order)
        self.assertLess(src.index('_intraday_shortfall('), src.index('_broker_cap_error('))
        self.assertLess(src.index('_broker_cap_error('), src.index('place_live_order('))


class ManualSizeFromFyersTest(__import__('unittest').TestCase):
    """Owner 2026-12-18 (100 BHARTIARTL @ 1,997 = ₹1,99,700 on ₹1,76,667 intraday capital, FYERS margin ₹40,020):
    a manual live order's size limit is FYERS's own intraday leverage, not the engine's 1x-capital cap."""
    def setUp(self):
        from server.models import BrokerConnection, Settings
        eng = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool, future=True)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng, future=True)()
        self.user = User(email='m@x', name='M', trading_mode='live', household_id=1)
        self.db.add(self.user); self.db.flush()
        self.db.add(BrokerConnection(user_id=self.user.id, broker='fyers', app_id='A', secret_enc='s', token_enc=b'x'))
        self.db.add(Settings(user_id=self.user.id, data={'risk_pct': 1.5}))
        self.db.commit()

    def post(self, qty, stop, margin, mode='live'):
        import asyncio
        from unittest.mock import AsyncMock, Mock, patch
        from server import order_engine as oe, scanners
        self.user.trading_mode = mode; self.db.commit()
        req = Mock(); req.json = AsyncMock(return_value={'symbol': 'NSE:BHARTIARTL-EQ', 'side': 'LONG', 'qty': qty,
                                                         'entry': 1997.0, 'stop': stop, 'order_type': 'market'})
        self.placed = []
        with patch.object(scanners, '_token_is_fresh_today', return_value=True), \
             patch('server.crypto.decrypt', return_value='T'), patch('server.routers.trading.decrypt', return_value='T', create=True), \
             patch('server.broker_orders.fetch_funds', return_value=177017.0), \
             patch('server.broker_orders.fetch_order_margin', **margin), \
             patch('server.broker_orders.place_live_order', side_effect=lambda *a, **k: self.placed.append(k) or 'OID1'), \
             patch.object(oe, '_manual_positions', return_value={}), patch.object(oe, '_fyers_held', return_value={}), \
             patch.object(oe, '_account_gate', return_value=(False, '', False)), patch.object(oe, '_price_map', return_value={}), \
             patch.object(oe, '_trading_capital', return_value=177885.0), \
             patch.object(oe, '_effective_capital', side_effect=lambda db, u, c, sd, cfg: 176667.0):
            r = asyncio.run(tr.place_order(req, self.user, self.db))
        return (r.status_code, json.loads(r.body).get('error', '')) if hasattr(r, 'status_code') else (200, r)

    OK = {'return_value': {'margin_total': 40020.0, 'margin_avail': 177017.0}}

    def test_100_shares_worth_more_than_the_capital_are_placed_when_fyers_funds_them(self):
        code, out = self.post(100, 1975.0, self.OK)                 # risk 2,200 <= 2,650
        self.assertEqual(code, 200, out)
        self.assertEqual((out['qty'], out['mode']), (100, 'live'))
        self.assertEqual(len(self.placed), 1)
        from server.models import Order
        self.assertEqual(self.db.query(Order).one().margin_used, 40020.0)

    def test_fyers_margin_is_the_limit(self):
        code, msg = self.post(500, 1995.0, {'return_value': {'margin_total': 200100.0, 'margin_avail': 177017.0}})
        self.assertEqual(code, 400); self.assertIn('Not enough margin', msg); self.assertEqual(self.placed, [])

    def test_the_risk_rule_still_bounds_it(self):
        code, msg = self.post(100, 1950.0, self.OK)                 # risk 4,700 > 2,650
        self.assertEqual(code, 400); self.assertIn('over your limit', msg); self.assertEqual(self.placed, [])

    def test_a_market_orders_risk_is_measured_from_the_farther_of_price_and_typed_entry(self):
        # Review: entry typed 0.05 above the stop + a large quantity passed the risk rule and filled at the market.
        import asyncio
        from unittest.mock import AsyncMock, Mock, patch
        from server import order_engine as oe, scanners
        def post(entry, stop, qty, price, order_type='market'):
            req = Mock(); req.json = AsyncMock(return_value={'symbol': 'NSE:BHARTIARTL-EQ', 'side': 'LONG', 'qty': qty,
                                                             'entry': entry, 'stop': stop, 'order_type': order_type})
            self.placed = []
            with patch.object(scanners, '_token_is_fresh_today', return_value=True), \
                 patch('server.crypto.decrypt', return_value='T'), \
                 patch('server.broker_orders.fetch_funds', return_value=177017.0), \
                 patch('server.broker_orders.fetch_order_margin', **self.OK), \
                 patch('server.broker_orders.place_live_order', side_effect=lambda *a, **k: self.placed.append(k) or 'OID1'), \
                 patch.object(oe, '_manual_positions', return_value={}), patch.object(oe, '_fyers_held', return_value={}), \
                 patch.object(oe, '_account_gate', return_value=(False, '', False)), \
                 patch.object(oe, '_price_map', return_value=({'BHARTIARTL': price} if price else {})), \
                 patch.object(oe, '_trading_capital', return_value=177885.0), \
                 patch.object(oe, '_effective_capital', side_effect=lambda db, u, c, sd, cfg: 176667.0):
                r = asyncio.run(tr.place_order(req, self.user, self.db))
            return r.status_code if hasattr(r, 'status_code') else 200
        self.assertEqual(post(1975.05, 1975.0, 100, 1997.0), 200)        # 22 x 100 = 2,200 at the price: within 2,650
        self.assertEqual(post(1975.05, 1975.0, 200, 1997.0), 400)        # 4,400 at the price (10 at the typed entry)
        self.assertEqual(self.placed, [])
        self.assertEqual(post(2010.0, 1975.0, 75, 1997.0), 200)          # typed entry farther than the price: 2,625
        self.assertEqual(post(2010.0, 1975.0, 80, 1997.0), 400)          # 2,800 from the typed entry
        self.assertEqual(post(1975.05, 1975.0, 200, 1997.0, order_type='limit'), 200)   # a limit fills at its price
        self.assertEqual(post(1975.05, 1975.0, 200, None), 200)          # no live price here: as before
    def test_without_a_margin_figure_the_platforms_own_cap_applies(self):
        from server.broker_orders import OrderError
        code, msg = self.post(88, 1975.0, {'side_effect': OrderError('down')})      # 1,75,736 fits balance and 1x
        self.assertEqual(code, 200, msg)
        code, msg = self.post(100, 1975.0, {'side_effect': OrderError('down')})
        self.assertEqual(code, 400); self.assertIn('could not be read', msg)
