"""Free-plan resilience layer: per-app rate governor + hard timeout + circuit breaker + 429 backoff +
funds cache + modify_order. These protect the FYERS quota (exceeding the per-minute cap >3x/day blocks
the account for the day) and keep a hung/erroring broker from stalling or looping the engine."""
import threading
import unittest
from unittest.mock import Mock, patch

from server import broker_orders as bo


class ResilienceTest(unittest.TestCase):
    def setUp(self):
        bo._GOVS.clear(); bo._BREAKERS.clear(); bo._FUNDS_CACHE.clear()

    # --- governor ---
    def test_single_call_passes_without_delay(self):
        self.assertEqual(bo._call('x', 'APP', lambda: {'s': 'ok'}), {'s': 'ok'})

    def test_governor_paces_a_burst(self):
        g = bo._Governor(); g.PER_SEC = 3; g.PER_MIN = 1000
        slept = []
        with patch.object(bo.time, 'sleep', lambda s: slept.append(s)):
            for _ in range(5):
                g.acquire()
        self.assertTrue(slept, 'governor should throttle once the per-second cap is hit')

    # --- timeout -> BrokerUnavailable ---
    def test_timeout_raises_broker_unavailable(self):
        with patch.object(bo, '_CALL_TIMEOUT', 0.1):
            with self.assertRaises(bo.BrokerUnavailable):
                bo._call('slow', 'APP', lambda: threading.Event().wait(2), retries=0)

    # --- 429 -> RateLimited ---
    def test_rate_limit_response_raises_rate_limited(self):
        with self.assertRaises(bo.RateLimited):
            bo._call('rl', 'APP', lambda: {'s': 'error', 'code': -429, 'message': 'too many requests'},
                     retries=0)

    def test_raised_429_is_typed_rate_limited(self):
        def boom():
            raise RuntimeError('HTTP 429 Too Many Requests')
        with self.assertRaises(bo.RateLimited):   # a RAISED 429 is backed-off + typed, not generic
            bo._call('x', 'APP', boom, retries=0)

    def test_minus_360_is_rate_limit(self):
        self.assertTrue(bo._rate_limited({'s': 'error', 'code': -360}))
        self.assertFalse(bo._rate_limited({'s': 'error', 'code': -99, 'message': 'rejected'}))
        self.assertFalse(bo._rate_limited({'s': 'ok', 'id': '1'}))

    # --- circuit breaker ---
    def test_breaker_opens_after_repeated_failures(self):
        for _ in range(bo._Breaker.FAIL_THRESHOLD):
            with self.assertRaises(bo.RateLimited):
                bo._call('rl', 'APP', lambda: {'s': 'error', 'code': -429}, retries=0)
        # circuit now open -> a fresh call fast-fails BEFORE touching the broker
        with self.assertRaises(bo.BrokerUnavailable):
            bo._call('x', 'APP', lambda: {'s': 'ok'}, retries=0)
        self.assertEqual(bo.broker_health('APP')['state'], 'open')

    def test_success_closes_the_breaker(self):
        bo._call('ok', 'APP', lambda: {'s': 'ok'}, retries=0)
        self.assertEqual(bo.broker_health('APP')['state'], 'closed')

    # --- retry-after header parsing (the one REST call we own) ---
    def test_retry_after_ms_preferred(self):
        self.assertAlmostEqual(bo._retry_after_seconds({'X-Retry-After-Ms': '500'}), 0.5)
        self.assertAlmostEqual(bo._retry_after_seconds({'Retry-After': '2'}), 2.0)
        self.assertIsNone(bo._retry_after_seconds({}))


class FundsCacheTest(unittest.TestCase):
    def setUp(self):
        bo._GOVS.clear(); bo._BREAKERS.clear(); bo._FUNDS_CACHE.clear()

    def _fy(self):
        fy = Mock()
        fy.funds.return_value = {'s': 'ok', 'fund_limit': [{'title': 'Available Balance', 'equityAmount': 50000}]}
        return fy

    def test_balance_is_cached_within_ttl(self):
        fy = self._fy()
        with patch.object(bo, '_model', return_value=fy):
            self.assertEqual(bo.fetch_funds('APP', 'T'), 50000.0)
            self.assertEqual(bo.fetch_funds('APP', 'T'), 50000.0)
        fy.funds.assert_called_once()   # 2nd read served from cache — quota saved

    def test_invalidate_forces_refetch(self):
        fy = self._fy()
        with patch.object(bo, '_model', return_value=fy):
            bo.fetch_funds('APP', 'T')
            bo.invalidate_funds('APP')
            bo.fetch_funds('APP', 'T')
        self.assertEqual(fy.funds.call_count, 2)


class ValkeyGovernorTest(unittest.TestCase):
    def setUp(self):
        bo._GOVS.clear()

    def test_falls_back_to_inprocess_without_valkey(self):
        with patch.object(bo, '_valkey_client', return_value=None):
            self.assertIsInstance(bo._gov('APP'), bo._Governor)

    def test_uses_valkey_when_available(self):
        with patch.object(bo, '_valkey_client', return_value=Mock()):
            self.assertIsInstance(bo._gov('APP'), bo._ValkeyGovernor)

    def test_acquire_returns_when_under_cap(self):
        c = Mock(); c.eval.return_value = 0
        bo._ValkeyGovernor(c, 'APP').acquire()
        c.eval.assert_called_once()

    def test_acquire_waits_then_proceeds(self):
        c = Mock(); c.eval.side_effect = [250, 0]   # 250ms to wait, then clear
        slept = []
        with patch.object(bo.time, 'sleep', lambda s: slept.append(s)):
            bo._ValkeyGovernor(c, 'APP').acquire()
        self.assertEqual(slept, [0.25])

    def test_valkey_error_falls_back_without_blocking(self):
        c = Mock(); c.eval.side_effect = RuntimeError('valkey down')
        bo._ValkeyGovernor(c, 'APP').acquire()   # must not raise — degrades to in-process


class ValkeyFundsCacheTest(unittest.TestCase):
    def setUp(self):
        bo._GOVS.clear(); bo._BREAKERS.clear(); bo._FUNDS_CACHE.clear()

    def test_hit_served_from_valkey_without_broker_call(self):
        c = Mock(); c.get.return_value = '50000.0'
        fy = Mock()
        with patch.object(bo, '_valkey_client', return_value=c), patch.object(bo, '_model', return_value=fy):
            self.assertEqual(bo.fetch_funds('APP', 'T'), 50000.0)
        fy.funds.assert_not_called()   # served from the shared cache

    def test_miss_fetches_then_writes_valkey(self):
        c = Mock(); c.get.return_value = None; c.eval.return_value = 0   # governor clear
        fy = Mock(); fy.funds.return_value = {'s': 'ok', 'fund_limit': [{'title': 'Available', 'equityAmount': 30000}]}
        with patch.object(bo, '_valkey_client', return_value=c), patch.object(bo, '_model', return_value=fy):
            self.assertEqual(bo.fetch_funds('APP', 'T'), 30000.0)
        c.setex.assert_called_once()


class BrokerPnlTest(unittest.TestCase):
    def setUp(self):
        bo._GOVS.clear(); bo._BREAKERS.clear(); bo._PNL_CACHE.clear()

    def _fy(self):
        fy = Mock()
        fy.positions.return_value = {'s': 'ok', 'netPositions': [
            {'symbol': 'NSE:X-EQ', 'netQty': 0, 'ltp': 100, 'realized_profit': 500, 'unrealized_profit': 0},
            {'symbol': 'NSE:Y-EQ', 'netQty': 10, 'ltp': 50, 'realized_profit': 0, 'unrealized_profit': -120},
        ]}
        return fy

    def test_snapshot_sums_broker_realized_and_unrealized(self):
        with patch.object(bo, '_valkey_client', return_value=None), patch.object(bo, '_model', return_value=self._fy()):
            snap = bo.broker_pnl_snapshot('APP', 'T')
        self.assertEqual((snap['realized'], snap['unrealized'], snap['total']), (500.0, -120.0, 380.0))
        self.assertEqual(snap['per_symbol']['X']['realized'], 500)

    def test_cached_reads_without_broker_call(self):
        fy = self._fy()
        with patch.object(bo, '_valkey_client', return_value=None), patch.object(bo, '_model', return_value=fy):
            self.assertIsNone(bo.broker_pnl_cached('APP'))   # cold -> no call, no spend
            bo.broker_pnl_snapshot('APP', 'T')               # engine warms it
            fy.positions.reset_mock()
            self.assertEqual(bo.broker_pnl_cached('APP')['total'], 380.0)
            bo.broker_pnl_snapshot('APP', 'T')               # within TTL -> served from cache
        fy.positions.assert_not_called()


class ModifyOrderTest(unittest.TestCase):
    def setUp(self):
        bo._GOVS.clear(); bo._BREAKERS.clear()

    def test_modify_builds_tick_aligned_payload(self):
        fy = Mock(); fy.modify_order.return_value = {'s': 'ok', 'code': 1101}
        with patch.object(bo, '_model', return_value=fy):
            bo.modify_live_order('APP', 'T', 'OID9', order_type=1, limit_price=222.13)
        self.assertEqual(fy.modify_order.call_args.kwargs['data'], {'id': 'OID9', 'type': 1, 'limitPrice': 222.15})

    def test_modify_stop_leg_uses_stop_price(self):
        fy = Mock(); fy.modify_order.return_value = {'s': 'ok'}
        with patch.object(bo, '_model', return_value=fy):
            bo.modify_live_order('APP', 'T', 'OID9', order_type=3, stop_price=95.03)
        self.assertEqual(fy.modify_order.call_args.kwargs['data'], {'id': 'OID9', 'type': 3, 'stopPrice': 95.05})

    def test_modify_rejection_raises(self):
        fy = Mock(); fy.modify_order.return_value = {'s': 'error', 'message': 'nope'}
        with patch.object(bo, '_model', return_value=fy):
            with self.assertRaises(bo.OrderError):
                bo.modify_live_order('APP', 'T', 'OID9', order_type=1, limit_price=10.0)


if __name__ == '__main__':
    unittest.main()
