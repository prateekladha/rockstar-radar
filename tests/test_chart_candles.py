"""Pure tests for the real in-app chart payload (scanners._chart_payload): native passthrough,
tf aggregation, and opening-range high/low. `time` is the bar's UTC epoch (the frontend shifts to
IST for display, like the Replay chart)."""
import unittest
from datetime import date

from radar.utils import market_dt
from server.scanners import _chart_payload

DAY = date(2026, 12, 7)


def rows(*specs):
    # specs: (hh:mm, open, high, low, close, volume) at IST-aware bar starts
    return [(market_dt(DAY, t), o, h, l, c, v) for (t, o, h, l, c, v) in specs]


class ChartPayloadTest(unittest.TestCase):
    def test_native_passthrough_and_opening_range(self):
        r = rows(('09:15', 100, 102, 99, 101, 10),
                 ('09:20', 101, 103, 100, 102, 20),
                 ('09:25', 102, 104, 101, 103, 30))
        p = _chart_payload(r, 'X', DAY.isoformat(), '5m', 5, '09:15', 5)
        self.assertEqual(len(p['candles']), 3)
        # OR window [09:15, 09:20) -> only the 09:15 bar
        self.assertEqual((p['or_high'], p['or_low']), (102, 99))
        # time is the UTC epoch of the IST bar start
        self.assertEqual(p['candles'][0]['time'], int(market_dt(DAY, '09:15').timestamp()))

    def test_aggregate_5m_to_15m(self):
        r = rows(('09:15', 100, 105, 99, 101, 10),
                 ('09:20', 101, 106, 100, 102, 20),
                 ('09:25', 102, 104, 98, 103, 30),
                 ('09:30', 103, 107, 101, 104, 40))
        p = _chart_payload(r, 'X', DAY.isoformat(), '15m', 5, '09:15', 5)
        # 09:15/09:20/09:25 fall in one 15m bucket (IST :15–:30); 09:30 starts the next
        self.assertEqual(len(p['candles']), 2)
        b0 = p['candles'][0]
        self.assertEqual((b0['open'], b0['high'], b0['low'], b0['close'], b0['volume']),
                         (100, 106, 98, 103, 60))
        self.assertEqual(p['candles'][1]['volume'], 40)

    def test_cannot_synthesise_finer_than_native(self):
        # 1m requested but native is 5m -> serve native (one bar per 5m), never fabricate 1m bars
        r = rows(('09:15', 100, 102, 99, 101, 10), ('09:20', 101, 103, 100, 102, 20))
        p = _chart_payload(r, 'X', DAY.isoformat(), '1m', 5, '09:15', 5)
        self.assertEqual(len(p['candles']), 2)


if __name__ == '__main__':
    unittest.main()


class ChartSourceTest(unittest.TestCase):
    """The chart loads the full session from the broker; the scanner's partial file is only a fallback."""
    def test_any_symbol_spelling_becomes_the_fyers_symbol(self):
        from server.scanners import chart_symbol
        for raw in ('SBIN', 'sbin', 'NSE:SBIN', 'NSE:SBIN-EQ'):
            self.assertEqual(chart_symbol(raw), 'NSE:SBIN-EQ')
        self.assertEqual(chart_symbol('M&M'), 'NSE:M&M-EQ')
        self.assertEqual(chart_symbol('BAJAJ-AUTO'), 'NSE:BAJAJ-AUTO-EQ')      # a hyphen in the ticker is not a suffix
        self.assertEqual(chart_symbol('NSE:XYZ-BE'), 'NSE:XYZ-BE')
        self.assertEqual(chart_symbol('SBIN-EQ'), 'NSE:SBIN-EQ')                 # suffix without the exchange prefix
        self.assertEqual(chart_symbol('NSE:NIFTY50-INDEX'), 'NSE:NIFTY50-INDEX')  # an index is not an equity

    def test_broker_candles_are_filtered_to_the_session_and_day(self):
        from unittest.mock import Mock, patch
        from datetime import datetime
        from radar.utils import IST
        from server import broker_orders as bo
        ep = lambda h, m, d=4: int(datetime(2026, 11, d, h, m, tzinfo=IST).timestamp())
        fy = Mock(); fy.history.return_value = {'s': 'ok', 'candles': [
            [ep(9, 0), 1, 1, 1, 1, 5], [ep(9, 15), 100, 101, 99, 100.5, 10], [ep(15, 25), 102, 103, 101, 102, 20],
            [ep(15, 40), 9, 9, 9, 9, 99], [ep(9, 15, 5), 7, 7, 7, 7, 7]]}
        bo._GOVS.clear(); bo._BREAKERS.clear()
        with patch.object(bo, '_model', return_value=fy), patch.object(bo, '_valkey_client', return_value=None):
            rows = bo.fetch_intraday_candles('A', 'T', symbol='NSE:X-EQ', day='2026-11-04', minutes=5)
        self.assertEqual([r[0] for r in rows], [ep(9, 15), ep(15, 25)])           # pre-open, post-close, other day dropped
        sent = fy.history.call_args.kwargs['data']
        self.assertEqual((sent['resolution'], sent['range_from'], sent['range_to'], sent['date_format']),
                         ('5', '2026-11-04', '2026-11-04', '1'))

    def test_chart_uses_the_broker_then_falls_back_and_explains(self):
        from unittest.mock import Mock, patch
        from datetime import datetime
        from radar.utils import IST
        from server import scanners as sc
        ep = lambda h, m: int(datetime(2026, 11, 4, h, m, tzinfo=IST).timestamp())
        full = [(ep(9, 15) + 300 * i, 100 + i, 101 + i, 99 + i, 100 + i, 10) for i in range(75)]
        sc._CHART_CACHE.clear()
        with patch.object(sc, '_data_creds', return_value=('A', 'T')), patch.object(sc, 'SCANNER_HOST', ''), \
             patch('server.broker_orders.fetch_intraday_candles', return_value=full) as f:
            out = sc.chart_candles(Mock(), Mock(id=1), 'X', '2026-11-04', '5m')      # bare ticker, as the Trades page sends
            self.assertEqual((len(out['candles']), out['source'], out['symbol']), (75, 'broker', 'NSE:X-EQ'))
            self.assertEqual((out['or_high'], out['or_low']), (101, 99))
            sc.chart_candles(Mock(), Mock(id=1), 'NSE:X-EQ', '2026-11-04', '5m')
            self.assertEqual(f.call_count, 1)                                         # second open served from cache
        sc._CHART_CACHE.clear()
        with patch.object(sc, '_data_creds', return_value=(None, None)), patch.object(sc, 'SCANNER_HOST', ''), \
             patch.object(sc, '_chart_candles_local', return_value={'candles': []}):
            out = sc.chart_candles(Mock(), Mock(id=1), 'X', '2026-11-04', '5m')
        self.assertEqual(out['candles'], [])
        self.assertIn('Log in to your broker', out['reason'])
        self.assertEqual(sc._CHART_CACHE, {})                # a "log in first" answer is never cached for others

    def test_data_calls_get_a_small_allowance_of_their_own(self):
        from unittest.mock import patch
        from server import broker_orders as bo
        bo._GOVS.clear()
        with patch.object(bo, '_valkey_client', return_value=None):
            data, orders = bo._gov('A:data'), bo._gov('A')
        self.assertEqual((data.PER_MIN, orders.PER_MIN), (30, 170))
        self.assertLessEqual(data.PER_MIN + orders.PER_MIN, 200)   # together still inside the app's limit

    def test_data_call_never_waits_in_the_pacer_and_the_chart_keeps_its_candles(self):
        import time
        from datetime import datetime
        from unittest.mock import Mock, patch
        from radar.utils import IST
        from server import broker_orders as bo, scanners as sc
        ep = int(datetime(2026, 11, 4, 9, 15, tzinfo=IST).timestamp())
        fy = Mock(); fy.history.return_value = {'s': 'ok', 'candles': [[ep + 300 * i, 100, 101, 99, 100, 10] for i in range(20)]}
        bo._GOVS.clear(); bo._BREAKERS.clear(); sc._CHART_CACHE.clear()
        with patch.object(bo, '_model', return_value=fy), patch.object(bo, '_valkey_client', return_value=None), \
             patch.object(bo, '_DATA_PER_MIN', 1), patch.object(bo, '_DATA_PER_SEC', 1), \
             patch.object(sc, '_data_creds', return_value=('A', 'T')), patch.object(sc, 'SCANNER_HOST', ''):
            first = sc.chart_candles(Mock(), Mock(id=1), 'X', '2026-11-04', '5m')
            self.assertEqual(len(first['candles']), 20)
            sc._CHART_CACHE[('NSE:X-EQ', '2026-11-04', '5m')] = (time.time() - 99999, first)   # cache entry now stale
            t0 = time.time()
            again = sc.chart_candles(Mock(), Mock(id=1), 'X', '2026-11-04', '5m')              # allowance (1/min) is used up
            self.assertLess(time.time() - t0, 1.0)                    # answered at once, did not sit in the pacer
            self.assertEqual(len(again['candles']), 20)               # still showing the last good candles
            self.assertEqual(fy.history.call_count, 1)                # and FYERS was not asked a second time
            with self.assertRaises(bo.RateLimited):
                bo.fetch_intraday_candles('A', 'T', symbol='NSE:Y-EQ', day='2026-11-04', minutes=5)
            self.assertEqual(bo.broker_health('A:data').get('state'), 'closed')    # a full allowance is not a failure
        bo._GOVS.clear()

    def test_a_burst_of_chart_opens_is_smoothed_not_refused(self):
        # Found on prod: four charts opened within a second -> the 3rd and 4th were refused by the per-second
        # limit and showed a single scanner candle. A burst now waits briefly; only the MINUTE limit refuses.
        import time
        from unittest.mock import patch
        from server import broker_orders as bo
        bo._GOVS.clear()
        with patch.object(bo, '_valkey_client', return_value=None):
            g = bo._gov('B:data')
            t0 = time.time()
            got = [g.try_acquire() for _ in range(6)]            # twice the per-second allowance, back to back
            self.assertEqual(got, [True] * 6)
            self.assertLess(time.time() - t0, 4.0)
            g.PER_MIN = 6                                        # now the minute allowance is exhausted
            t0 = time.time()
            self.assertFalse(g.try_acquire())
            self.assertLess(time.time() - t0, 0.5)               # refused at once, no queueing
        bo._GOVS.clear()

    def test_the_shared_valkey_pacer_also_uses_the_small_data_allowance(self):
        from unittest.mock import Mock, patch
        from server import broker_orders as bo
        bo._GOVS.clear()
        client = Mock(); client.eval.return_value = 0
        with patch.object(bo, '_valkey_client', return_value=client):
            self.assertTrue(bo._gov('A:data').try_acquire()); bo._gov('A').acquire()
        limits = [c.args[-2:] for c in client.eval.call_args_list]
        self.assertEqual(limits, [(3, 30), (8, 170)])            # data first, then orders
        self.assertEqual(bo._gov('A:data')._fallback.PER_MIN, 30)
        bo._GOVS.clear()

    def test_a_failing_broker_is_not_asked_again_on_every_poll(self):
        from unittest.mock import Mock, patch
        from server import scanners as sc
        from server.broker_orders import OrderError
        sc._CHART_CACHE.clear()
        with patch.object(sc, '_data_creds', return_value=('A', 'T')), patch.object(sc, 'SCANNER_HOST', ''), \
             patch.object(sc, '_chart_candles_local', return_value={'candles': []}), \
             patch('server.broker_orders.fetch_intraday_candles', side_effect=OrderError('history: timed out')) as f:
            for _ in range(5):                               # an open chart polling
                out = sc.chart_candles(Mock(), Mock(id=1), 'X', '2026-11-04', '5m')
        self.assertEqual(f.call_count, 1)                    # the failure is remembered for a few seconds
        self.assertIn('Could not read candles', out['reason'])

    def test_chart_calls_do_not_share_the_order_breaker_or_workers(self):
        from unittest.mock import Mock, patch
        from server import broker_orders as bo
        bo._GOVS.clear(); bo._BREAKERS.clear()
        fy = Mock(); fy.history.side_effect = ConnectionError('data host down')
        with patch.object(bo, '_model', return_value=fy), patch.object(bo, '_valkey_client', return_value=None):
            for _ in range(6):
                try:
                    bo.fetch_intraday_candles('A', 'T', symbol='NSE:X-EQ', day='2026-11-04', minutes=5)
                except bo.OrderError:
                    pass
            self.assertNotEqual(bo.broker_health('A:data').get('state'), 'closed')   # the DATA breaker tripped
            self.assertEqual(bo.broker_health('A').get('state'), 'closed')           # the ORDER breaker did not


if __name__ == '__main__':
    unittest.main()
