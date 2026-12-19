"""SMC audit, second pass (2026-12-19): the remaining S-A/S-B items, each behind a key that defaults to the fix and
only acts with `smc_incremental_structure` on (OFF = before, test_smc_switches_off.py).

  S-A3  structure gate = the owner's rule ("an aligned break today not cancelled by a later opposite break")
  S-A4  smc_zone_swing_size      premium/discount = session size-10 dealing range with trailing extension
  S-A5  smc_luxalgo_strong_weak  strong high = swing trend bearish, strong low = swing trend bullish
  S-A6/7 smc_structural_pricing  stop at the trigger's invalidation; liquidity only next to it; ATR floor = floor
  S-A8  smc_luxalgo_equal_levels equal highs/lows: 0.1 x ATR(200) at the confirming bar, retired once taken
  S-A10 ATR(200) over the full history (the structure state's)
  (fidelity) smc_luxalgo_internal_guard: Pine's extraCondition - no internal break / trend / block at a swing level
  S-B3 one score implementation; S-B6 block_type, FVG confluence; S-B7 per-stock freshness (order engine);
  S-B8 SMC candles corrected to the official ones; S-B2 backtest daily ATR point in time.
The LuxAlgo reference is tests/smc_pine_reference.py: a literal transliteration of the Pine bar loop that shares
no code with radar.smc_luxalgo.
"""
import math
import os
import unittest.mock
import random
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from radar import smc_luxalgo as lx
from radar.models import Candle, Instrument, SMCOrderBlock, SMCPivot, SMCZone, Tick, SMCFairValueGap
from radar.smc_engine import (SMCEngine, derive_smc_trade_plan, calculate_smc_score,
                              calculate_smc_score_with_breakdown, zone_range, calculate_zones, get_current_zone,
                              structure_state_kwargs, _break_dict)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from smc_pine_reference import pine_smc                                       # noqa: E402
from test_smc_structure_incremental import read_days, _history_dir, walk, flat    # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
CFG = {'smc_faithful_detectors': True, 'smc_incremental_structure': True, 'smc_luxalgo_ob_freshness': True,
       'use_level_engine': True, 'smc_sweep_entry': True}


def engine(cfg=None, datr=2.0):
    return SMCEngine([Instrument('X', daily_atr_pct=datr)], dict(CFG, **(cfg or {})))


def state_vs_pine(test, cs, **kw):
    """Feed `cs` to a StructureState (engine's construction) and to the Pine reference; assert they agree."""
    st = lx.StructureState(**dict(structure_state_kwargs(CFG), **kw))
    st.swing.max_breaks = st.internal.max_breaks = 10 ** 9
    st.swing.max_blocks = st.internal.max_blocks = 10 ** 9
    ref = pine_smc(cs)
    for i, c in enumerate(cs):
        st.update(c)
        test.assertEqual(st.trend, {1: 'BULLISH', -1: 'BEARISH'}.get(ref['trend_by_bar'][i], 'NEUTRAL'), i)
        test.assertEqual((st.top, st.bottom), ref['trailing_by_bar'][i], i)       # Strong/Weak High/Low levels
    test.assertEqual([(b['time'], b['bias'], b['kind'], b['level']) for b in st.swing.breaks], ref['swing_breaks'])
    test.assertEqual([(b['time'], b['bias'], b['kind'], b['level']) for b in st.internal.breaks],
                     ref['internal_breaks'])
    for tr, rb in ((st.swing, ref['swing_blocks']), (st.internal, ref['internal_blocks'])):
        got = sorted((b.time, b.bias, b.high, b.low, not b.mitigated) for b in tr.blocks)
        want = sorted((b['time'], b['bias'], b['high'], b['low'], b['alive']) for b in rb)
        test.assertEqual(got, want)
    # equal highs/lows: every pool kept is one the reference found, and every pool not yet traded through
    # (no later candle beyond it) is kept
    refs = [(k, round(lv, 9), at) for k, lv, at in ref['eq']]
    test.assertTrue({(p['kind'], round(p['level'], 9), p['at']) for p in st.pools} <= set(refs))
    alive = [r for r in refs if not any(c.at > r[2] and ((c.high > r[1]) if r[0] == 'HIGH' else (c.low < r[1]))
                                        for c in cs)]
    test.assertEqual(sorted((p['kind'], round(p['level'], 9), p['at']) for p in st.pools if p['taken_at'] is None),
                     sorted(alive))
    return st, ref


class StructureStateIsLuxAlgo(unittest.TestCase):
    """Breaks, trend, order blocks (with mitigation), equal highs/lows: bar for bar the Pine loop."""

    def test_random_walks(self):
        guarded = 0
        for seed, vol in ((1, 0.004), (2, 0.0015), (3, 0.006), (4, 0.003)):
            cs = walk(2500, seed, vol=vol)
            st, ref = state_vs_pine(self, cs)
            old = lx.StructureState()                       # the first incremental version: no guard
            for c in cs:
                old.update(c)
            guarded += sum(1 for b in old.internal.breaks if not b.get('shown', True))
        self.assertGreater(guarded, 0)                      # the walks do exercise extraCondition

    @unittest.skipUnless(_history_dir(), 'no 5-minute history on disk')
    def test_real_candles(self):
        n = 0
        for sym in ('RELIANCE', 'ABB', 'SBIN', 'INFY', 'TATASTEEL', 'DIXON'):
            days = read_days(sym)
            if len(days) < 40:
                continue
            state_vs_pine(self, [c for d in days[-60:] for c in d])
            n += 1
        self.assertGreaterEqual(n, 4)

    def test_internal_guard_off_is_the_previous_tracker(self):
        cs = walk(1500, 5)
        a, b = lx.StructureState(), lx.StructureState(internal_guard=False, equal_size=0, zone_size=0)
        for c in cs:
            a.update(c); b.update(c)
        self.assertEqual(a.internal.breaks, b.internal.breaks)

    def test_internal_blocks_are_labelled_internal(self):
        e = engine()
        cs = walk(700, 8)
        e.load_historical_candles('X', cs)
        kinds = {b.block_type for b in e.states['X'].order_blocks}
        self.assertIn('INTERNAL', kinds)
        self.assertTrue(kinds <= {'INTERNAL', 'SWING'})


def pine_atr200(cs, n=200):
    """ta.atr(200) per bar: 0 (na) for the first n-1 bars, the SMA of the first n true ranges, then RMA."""
    out, trs, a = [], [], 0.0
    for t, c in enumerate(cs):
        tr = c.high - c.low if t == 0 else max(c.high - c.low, abs(c.high - cs[t - 1].close), abs(c.low - cs[t - 1].close))
        trs.append(tr)
        if t == n - 1:
            a = sum(trs) / n
        elif t >= n:
            a = (a * (n - 1) + tr) / n
        out.append(a)
    return out


class PineAtr(unittest.TestCase):
    def test_atr200_is_na_then_sma_seeded_rma(self):
        cs = walk(600, 23)
        st = lx.StructureState(pine_atr=True)
        want = pine_atr200(cs)
        for t, c in enumerate(cs):
            st.update(c)
            self.assertAlmostEqual(st.atr200, want[t], places=9)
        self.assertEqual(want[198], 0.0)

    def test_engine_uses_it(self):
        self.assertTrue(structure_state_kwargs(CFG)['pine_atr'])
        self.assertFalse(structure_state_kwargs(dict(CFG, smc_luxalgo_atr200=False))['pine_atr'])


class EqualLevels(unittest.TestCase):
    def test_pool_taken_before_it_is_confirmed_is_born_taken(self):
        """LAURUSLABS 2026-12-04 case: the bar right after the 2nd pivot already trades through the level; the
        pool is confirmed 3 bars after the pivot and must not be listed as resting liquidity."""
        t0 = datetime(2026, 12, 4, 9, 15, tzinfo=IST)
        # pivot lows 100.0 (bar 3) and 99.9 (bar 10): equal, pool level 99.95; bar 11 (99.92) is above the pivot
        # (so bar 10 is still a pivot) but below the pool - the pool is taken before bar 13 confirms it
        lows = [105, 104, 103, 100.0, 103, 104, 105, 106, 105, 104, 99.9, 99.92, 101, 102, 103, 104]
        cs = [Candle(at=t0 + timedelta(minutes=5 * i), open=l + 1, high=l + 2, low=l, close=l + 1, volume=1)
              for i, l in enumerate(lows)]
        st = lx.StructureState(equal_size=3)
        st._atr = 5.0                                         # a wide tolerance: 0.1 x 5 = 0.5
        for c in cs:
            st.update(c)
        lows_ = [p for p in st.pools if p['kind'] == 'LOW']
        self.assertTrue(lows_)
        p = lows_[-1]
        self.assertEqual((p['at'], round(p['level'], 6)), (cs[10].at, 99.95))
        self.assertEqual(p['taken_at'], cs[11].at)            # traded through before the confirmation
        self.assertEqual(st.live_pools('LOW', cs[-1].at), [])

    def test_tolerance_is_atr200_at_the_confirming_bar(self):
        cs = walk(1200, 21, vol=0.0015)
        st = lx.StructureState(equal_size=3, pine_atr=True)
        atr = pine_atr200(cs)
        want = []
        last = {'HIGH': None, 'LOW': None}
        for idx, kind in lx._pivot_events(cs, 3):
            lvl = cs[idx].high if kind == 'HIGH' else cs[idx].low
            t = idx + 3                                       # the bar that confirms it
            if last[kind] is not None and abs(lvl - last[kind]) < 0.1 * atr[t]:
                want.append((kind, (lvl + last[kind]) / 2, cs[idx].at))
            last[kind] = lvl
        for c in cs:
            st.update(c)
        got = [(p['kind'], p['level'], p['at']) for p in st.pools]
        self.assertEqual(got, want[-len(got):])
        self.assertGreater(len(got), 3)

    def test_engine_lists_only_untaken_pools(self):
        e = engine()
        cs = walk(700, 22, vol=0.0015)
        e.load_historical_candles('X', cs[:300])
        seen = 0
        for c in cs[300:]:
            e.process_candle('X', c)
            st = e.states['X']
            body = st.candles[:-1]
            for p in st.structure.pools:
                lvl = p['level']
                taken = any(x.at > p['at'] and ((x.high > lvl) if p['kind'] == 'HIGH' else (x.low < lvl))
                            for x in body if x.at >= st.candles[0].at)
                lst = st.equal_highs if p['kind'] == 'HIGH' else st.equal_lows
                if taken:
                    self.assertNotIn(lvl, lst)
                    seen += 1
        self.assertGreater(seen, 0)


class StrongWeakIsLuxAlgo(unittest.TestCase):
    def test_strong_high_is_the_trailing_top_flagged_by_trend(self):
        from radar.smc_engine import key_levels
        e = engine()
        cs = walk(900, 31)
        e.load_historical_candles('X', cs[:300])
        trends, differs = set(), 0
        for c in cs[300:]:
            e.process_candle('X', c)
            e.process_tick('X', Tick('X', c.close, c.at + timedelta(minutes=5)))
            st = e.states['X']
            trends.add(st.trend)
            kh, kl = key_levels(st)
            self.assertEqual((kh.level, kh.is_strong), (st.structure.top, st.trend == 'BEARISH'))
            self.assertEqual((kl.level, kl.is_strong), (st.structure.bottom, st.trend == 'BULLISH'))
            differs += kh.level != st.swing_high.level            # the trailing top is not the pivot
            o = st.opportunity
            if o is not None:
                self.assertEqual(o.strong_high if kh.is_strong else o.weak_high, kh.level)
                self.assertEqual(o.strong_low if kl.is_strong else o.weak_low, kl.level)
            self.assertIs(st.swing_high, st.structure.swing.last_high)   # the mechanics keep the pivot
        self.assertEqual(trends & {'BULLISH', 'BEARISH'}, {'BULLISH', 'BEARISH'})
        self.assertGreater(differs, 0)

    def test_key_off_keeps_the_previous_meaning(self):
        from radar.smc_engine import key_levels
        e = engine({'smc_luxalgo_strong_weak': False})
        cs = walk(600, 31)
        e.load_historical_candles('X', cs)
        st = e.states['X']
        self.assertIs(st.swing_high, st.structure.swing.last_high)
        self.assertEqual(key_levels(st), (st.swing_high, st.swing_low))


class SessionDealingRange(unittest.TestCase):
    def _reference(self, cs, size=10):
        """the design: per session, top/bottom = first candle, extended each candle; a size-10 pivot of this
        session resets it (pivot known `size` bars after its bar)."""
        events = {idx + size: (idx, kind) for idx, kind in lx._pivot_events(cs, size)}
        out, day, top, bot = [], None, None, None
        for t, c in enumerate(cs):
            if c.at.date() != day:
                day, top, bot = c.at.date(), c.high, c.low
            else:
                top, bot = max(top, c.high), min(bot, c.low)
            ev = events.get(t)
            if ev and cs[ev[0]].at.date() == day:
                if ev[1] == 'HIGH':
                    top = cs[ev[0]].high
                else:
                    bot = cs[ev[0]].low
            out.append((top, bot))
        return out

    def test_engine_range_is_the_session_size10_range(self):
        cs = walk(900, 41)
        ref = self._reference(cs)
        e = engine()
        e.load_historical_candles('X', cs[:300])
        for t in range(300, 900):
            e.process_candle('X', cs[t])
            st = e.states['X']
            self.assertEqual((st.zone_hi, st.zone_lo), ref[t], t)
            self.assertEqual(zone_range(st), ref[t])

    def test_price_beyond_the_range_is_still_in_a_zone(self):
        cs = walk(400, 42)
        e = engine()
        e.load_historical_candles('X', cs)
        st = e.states['X']
        hi, lo = zone_range(st)
        for px in (hi * 1.01, lo * 0.99):
            e.process_tick('X', Tick('X', px, cs[-1].at + timedelta(minutes=5, seconds=10)))
            zhi, zlo = zone_range(st, px)
            z = get_current_zone(px, calculate_zones(zhi, zlo))
            self.assertIsNotNone(z)
            self.assertEqual(z.zone_type, 'PREMIUM' if px > hi else 'DISCOUNT')
            self.assertGreater(calculate_smc_score(st, px), 0)

    def test_a_new_session_starts_a_new_range(self):
        cs = walk(400, 43)
        e = engine()
        e.load_historical_candles('X', cs)
        st = e.states['X']
        nxt = (cs[-1].at + timedelta(days=1)).replace(hour=9, minute=15)
        e.process_tick('X', Tick('X', 500.0, nxt))
        e.process_tick('X', Tick('X', 505.0, nxt + timedelta(seconds=20)))
        self.assertEqual(zone_range(st, 504.0), (505.0, 500.0))   # yesterday's range is gone

    def test_key_zero_keeps_the_swing_leg_range(self):
        e = engine({'smc_zone_swing_size': 0})
        e.load_historical_candles('X', walk(400, 44))
        st = e.states['X']
        self.assertIsNone(st.zone_hi)
        self.assertEqual(zone_range(st), (st.swing_high.level, st.swing_low.level)
                         if st.swing_high.level > st.swing_low.level else zone_range(st))

    def test_ticks_extend_the_range_until_the_bar_closes(self):
        cs = walk(400, 45)
        e = engine()
        e.load_historical_candles('X', cs)
        st = e.states['X']
        hi, lo = zone_range(st)
        e.process_tick('X', Tick('X', hi + 1, cs[-1].at + timedelta(minutes=5)))
        e.process_tick('X', Tick('X', hi - 0.1, cs[-1].at + timedelta(minutes=5, seconds=30)))
        self.assertEqual(zone_range(st, hi - 0.1)[0], hi + 1)       # the bar's high so far stays in the range


class StructuralPricing(unittest.TestCase):
    """Stop at what the setup is (block / sweep wick), liquidity only next to it, ATR floor only as a floor."""

    def _state(self, cfg=None, datr=0.2):
        e = engine(cfg, datr=datr)
        st = e.states['X']
        st.candles = flat(120)
        st.atr = 0.5
        st.trailing_high, st.trailing_low = 110.0, 90.0
        st.swing_high = SMCPivot(108.0, st.candles[10].at, 10, 'HIGH')
        st.swing_low = SMCPivot(95.0, st.candles[20].at, 20, 'LOW')
        st.order_blocks = [SMCOrderBlock(high=100.5, low=99.5, time=st.candles[-30].at, bias='BULLISH',
                                         block_type='INTERNAL', body_high=100.2, body_low=99.8)]
        return e, st

    Z = SMCZone('DISCOUNT', 101.0, 95.0)

    def plan(self, e, st, price=100.0, zone=None):
        return derive_smc_trade_plan(st, zone or self.Z, price, e.config)

    def test_block_edge_and_labels(self):
        e, st = self._state({'smc_atr_stop_floor': True, 'smc_stop_beyond_liquidity': True})
        p = self.plan(e, st)
        self.assertEqual((p['stop_source'], p['stop_basis'], p['stop_level'], p['stop']),
                         ('order_block', 'order_block', 99.5, 99.45))

    def test_farthest_pool_is_not_the_stop(self):
        # the swing low 95 sits 4.5 below the block: the old rule put the stop beyond it (94.95)
        e, st = self._state({'smc_stop_beyond_liquidity': True})
        self.assertEqual(self.plan(e, st)['stop'], 99.45)

    def test_pool_just_beyond_the_block_moves_the_stop(self):
        e, st = self._state({'smc_stop_beyond_liquidity': True})
        st.equal_lows = [99.2, 99.8]           # 99.2: within one ATR (0.5) below the block; 99.8: inside it
        p = self.plan(e, st)
        self.assertEqual((p['stop_source'], p['stop_basis'], p['stop']), ('liquidity', 'order_block', 99.15))

    def test_floor_is_only_a_floor_and_labelled(self):
        e, st = self._state({'smc_atr_stop_floor': True, 'smc_atr_stop_floor_mult': 0.5}, datr=2.0)
        p = self.plan(e, st)                    # floor 1.0 below 100 > 0.55 to the block
        self.assertEqual((p['stop_source'], p['stop_basis'], p['stop'], p['stop_level']),
                         ('atr_floor', 'order_block', 99.0, 99.5))
        e, st = self._state({'smc_atr_stop_floor': True, 'smc_atr_stop_floor_mult': 0.5}, datr=0.2)
        self.assertEqual(self.plan(e, st)['stop_source'], 'order_block')

    def test_sweep_stop_is_the_sweep_wick(self):
        e, st = self._state()
        st.order_blocks = []
        st.equal_lows = [99.6]
        last = st.candles[-1]
        st.candles[-1] = Candle(at=last.at, open=100.0, high=100.3, low=99.4, close=100.1, volume=1)
        p = self.plan(e, st, price=100.1)
        self.assertTrue(p['in_sweep'])
        self.assertEqual((p['stop_source'], p['stop_level'], p['stop']), ('sweep', 99.4, round(99.4 - 0.05005, 2)))

    def test_short_mirror(self):
        e, st = self._state({'smc_stop_beyond_liquidity': True})
        st.order_blocks = [SMCOrderBlock(high=100.5, low=99.5, time=st.candles[-30].at, bias='BEARISH',
                                         block_type='SWING', body_high=100.2, body_low=99.8)]
        st.swing_low = SMCPivot(92.0, st.candles[20].at, 20, 'LOW')
        st.equal_highs = [100.8, 104.0]
        p = self.plan(e, st, zone=SMCZone('PREMIUM', 108.0, 99.0))
        self.assertEqual((p['side'], p['stop_source'], p['stop']), ('SHORT', 'liquidity', 100.85))

    def test_key_off_is_the_previous_pricing(self):
        e, st = self._state({'smc_structural_pricing': False, 'smc_stop_beyond_liquidity': True})
        self.assertEqual(self.plan(e, st)['stop'], 94.95)


class OrderEngineLabelAndFreshness(unittest.TestCase):
    def test_label_is_what_set_the_stop(self):
        from server.order_engine import _smc_stop_label
        self.assertEqual(_smc_stop_label({'stop_source': 'atr_floor', 'stop_basis': 'order_block',
                                          'stop_level': 99.5, 'in_fresh_ob': True}, {}),
                         'daily-ATR floor stop (OB at 99.5)')
        self.assertEqual(_smc_stop_label({'stop_source': 'order_block', 'stop_basis': 'order_block',
                                          'stop_level': 99.5}, {}), 'OB stop')
        self.assertEqual(_smc_stop_label({'stop_source': 'sweep', 'stop_basis': 'sweep'}, {}), 'sweep-wick stop')
        self.assertEqual(_smc_stop_label({'in_fresh_ob': True}, {}), 'OB stop')      # older scanner rows

    def test_stale_price_is_refused(self):
        from server.order_engine import _smc_price_stale
        from radar.utils import now_ist
        now = now_ist()
        self.assertIsNone(_smc_price_stale({'price_time': (now - timedelta(seconds=5)).isoformat()}, {}))
        self.assertIsNone(_smc_price_stale({'price_time': (now + timedelta(seconds=1)).isoformat()}, {}))  # skew
        self.assertIn('old', _smc_price_stale({'price_time': (now - timedelta(seconds=95)).isoformat()}, {}))
        self.assertIsNone(_smc_price_stale({'price_time': (now - timedelta(seconds=95)).isoformat()},
                                           {'smc_require_fresh_price': False}))

    def test_stale_price_fails_closed(self):
        from server.order_engine import _smc_price_stale
        from radar.utils import now_ist
        now = now_ist()
        self.assertIsNotNone(_smc_price_stale({}, {}))                                       # no time at all
        self.assertIsNotNone(_smc_price_stale({'price_time': 'garbage'}, {}))
        self.assertIsNotNone(_smc_price_stale({'price_time': now.replace(tzinfo=None).isoformat()}, {}))   # naive
        self.assertIn('future', _smc_price_stale({'price_time': (now + timedelta(seconds=10)).isoformat()}, {}))

    def test_reward_risk_at_the_live_price(self):
        from server.order_engine import _smc_rr_now_why
        cfg = {'smc_min_net_reward_risk': 2.0, 'estimated_roundtrip_cost_pct': 0.15}
        self.assertIsNone(_smc_rr_now_why('LONG', 100.0, 99.0, 103.0, cfg))           # (3 - 0.15) / 1 = 2.85
        self.assertIn('below the minimum', _smc_rr_now_why('LONG', 101.0, 99.0, 103.0, cfg))   # moved up: 0.92
        self.assertIn('beyond the stop', _smc_rr_now_why('LONG', 98.9, 99.0, 103.0, cfg))
        self.assertIn('beyond the target', _smc_rr_now_why('SHORT', 94.0, 101.0, 95.0, cfg))
        self.assertIsNone(_smc_rr_now_why('SHORT', 100.0, 101.0, 97.0, cfg))
        self.assertIsNone(_smc_rr_now_why('LONG', 101.0, 99.0, 103.0, cfg, check_rr=False))   # rule switched off
        self.assertIsNone(_smc_rr_now_why('LONG', 101.0, 99.0, None, cfg))                    # let-run ticket
        self.assertIsNotNone(_smc_rr_now_why('LONG', None, 99.0, 103.0, cfg))                 # no price: refuse

    def test_semi_confirm_rechecks_the_ticket_now(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from server import order_engine as oe
        from radar.utils import now_ist
        cfg = {'smc_min_net_reward_risk': 2.0, 'estimated_roundtrip_cost_pct': 0.15}
        user = SimpleNamespace(sim_enabled=False, settings=None)
        o = SimpleNamespace(source='auto_smc', symbol='NSE:ABC-EQ', side='LONG', stop=99.0, target=103.0)
        row = {'symbol': 'NSE:ABC-EQ', 'price': 100.0, 'price_time': now_ist().isoformat(), 'trade': {'side': 'LONG'}}
        with patch.object(oe.scanners, 'smc_state', return_value={'opportunities': [row]}), \
                patch.object(oe, '_price_map', return_value={'ABC': 100.0}):
            self.assertIsNone(oe._smc_confirm_why(None, user, o, cfg))
        with patch.object(oe.scanners, 'smc_state', return_value={'opportunities': [row]}), \
                patch.object(oe, '_price_map', return_value={'ABC': 101.0}):
            self.assertIn('below the minimum', oe._smc_confirm_why(None, user, o, cfg))
        stale = dict(row, price_time=(now_ist() - timedelta(minutes=5)).isoformat())
        with patch.object(oe.scanners, 'smc_state', return_value={'opportunities': [stale]}), \
                patch.object(oe, '_price_map', return_value={'ABC': 100.0}):
            self.assertIn('old', oe._smc_confirm_why(None, user, o, cfg))
        orb = SimpleNamespace(source='auto', symbol='NSE:ABC-EQ', side='LONG', stop=99.0, target=103.0)
        self.assertIsNone(oe._smc_confirm_why(None, user, orb, cfg))


class OneScore(unittest.TestCase):
    def test_breakdown_is_the_score(self):
        n = 0
        for seed, cfg in ((51, {}), (52, {'smc_incremental_structure': False}), (53, {'smc_faithful_detectors': False})):
            cs = walk(500, seed)
            e = engine(cfg)
            e.load_historical_candles('X', cs[:300])
            for c in cs[300:]:
                st = e.states['X']
                for px in (c.open, c.low, c.high, c.close):
                    e.process_tick('X', Tick('X', px, c.at))
                    s, bd = calculate_smc_score_with_breakdown(st, px)
                    self.assertEqual(s, calculate_smc_score(st, px))
                    self.assertEqual(bd['final_score'], s)
                    parts = (bd['zone_score'] + bd['key_level_score'] + bd['order_block_score'] + bd['fvg_score']
                             + bd['liquidity_score'] + bd['structure_score'] + bd['recency_score'])
                    self.assertAlmostEqual(parts, bd['raw_total'])
                    n += 1
                e.process_candle('X', c)
        self.assertGreater(n, 1000)


class OfficialCandles(unittest.TestCase):
    def test_correction_equals_an_engine_fed_the_official_bars(self):
        cs = walk(500, 61)
        live = [Candle(c.at, c.open, c.high * 1.002 if i % 7 == 0 else c.high, c.low, c.close, c.volume + 1)
                for i, c in enumerate(cs)]
        a, b = engine(), engine()
        a.load_historical_candles('X', cs[:300])
        b.load_historical_candles('X', cs[:300])
        for i in range(300, 500):
            a.process_candle('X', live[i])
            b.process_candle('X', cs[i])
            if i % 5 == 4:
                fixed = a.reconcile_official('X', cs[i - 4:i + 1])
                self.assertGreater(fixed, 0)
        sa, sb = a.states['X'], b.states['X']
        self.assertEqual([(c.at, c.high, c.volume) for c in sa.candles], [(c.at, c.high, c.volume) for c in sb.candles])
        self.assertEqual(sa.structure.shown_breaks(), sb.structure.shown_breaks())
        self.assertEqual([(o.time, o.mitigated) for o in sa.order_blocks], [(o.time, o.mitigated) for o in sb.order_blocks])
        self.assertEqual(a.reconcile_official('X', cs[490:500]), 0)


class ConfluenceFvg(unittest.TestCase):
    def test_fvg_strength_is_real(self):
        from radar import confluence_stack
        e = engine()
        e.load_historical_candles('X', walk(300, 71))
        st = e.states['X']
        px = st.candles[-1].close
        st.fair_value_gaps = [SMCFairValueGap(high=px + 1, low=px - 1, time=st.candles[-5].at, bias='BULLISH',
                                              gap_size_pct=0.4)]
        a = confluence_stack.compute_confluence_stack(st, 'LONG', config=e.config)
        b = confluence_stack.compute_confluence_stack(st, 'SHORT', config=e.config)
        self.assertGreater(a['components']['fvg'], 0)
        self.assertEqual(b['components']['fvg'], 0)
        off = dict(e.config, smc_incremental_structure=False)          # switches off: the previous figures
        self.assertEqual(confluence_stack.compute_confluence_stack(st, 'LONG', config=off)['components']['fvg'], 0)
        self.assertEqual(confluence_stack.compute_confluence_stack(st, 'LONG')['components']['fvg'], 0)


class BacktestDailyAtrIsPointInTime(unittest.TestCase):
    def test_no_future_session(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
        import backtest as bt
        cs = walk(75 * 20, 81)
        by = bt._daily_atr_pct_by_day(cs)
        days = sorted(by)
        self.assertEqual(by[days[0]], 0.0)
        for k, d in enumerate(days):
            prior = [c for c in cs if c.at.date() < d]
            self.assertAlmostEqual(by[d], bt._daily_atr_pct(prior) if prior else 0.0)

    def test_a_day_without_a_prior_session_keeps_the_last_known(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
        import backtest as bt
        cs = walk(75 * 6, 82)
        bad = cs[75 * 2].at.date()                  # a session whose close is 0: contributes no range
        cs = [Candle(c.at, c.open, c.high, c.low, 0.0 if (c.at.date() == bad and i % 75 == 74) else c.close,
                     c.volume) for i, c in enumerate(cs)]
        by = bt._daily_atr_pct_by_day(cs)
        days = sorted(by)
        self.assertTrue(all(by[d] > 0 for d in days[1:]))


class SeedDepth(unittest.TestCase):
    def test_seed_days(self):
        from radar.service import smc_seed_days
        self.assertEqual(smc_seed_days({}), 90)
        self.assertEqual(smc_seed_days({'smc_seed_days': 300}), 100)       # FYERS: 100 days per request
        self.assertEqual(smc_seed_days({'smc_seed_days': 'x'}), 90)

    def test_the_morning_fetch_asks_for_the_seed_window_in_one_request(self):
        from radar import service
        from datetime import date
        calls = []

        class A:
            def history(self, sym, res, frm, to):
                calls.append((sym, frm, to))
                return []
        import tempfile
        with tempfile.TemporaryDirectory() as d, \
                unittest.mock.patch.object(service, 'smc_cache_path', return_value=Path(d) / 'c.json'):
            service.cache_smc_history(A(), ['NSE:X-EQ'], date(2026, 12, 18), {'smc_seed_days': 90})
        self.assertEqual(len(calls), 1)
        self.assertGreaterEqual((calls[0][2] - calls[0][1]) / 86400, 89.9)


@unittest.skipUnless(_history_dir(), 'no 5-minute history on disk')
class StructureGateIsTheOwnersRule(unittest.TestCase):
    """S-A3 on real candles, live-style (a fresh engine each morning seeded with the prior sessions, ticks then
    the candle): at every tick with a tradeable plan, the order engine's gate on the exported latest break
    (`_smc_after_structure_break`) == "an aligned break today from 09:30 not cancelled by a later opposite break"
    evaluated on the engine's FULL list of breaks."""

    def test_gate_equals_the_literal_rule(self):
        from server.order_engine import _smc_after_structure_break
        checked = passed = 0
        for sym in ('RELIANCE', 'ABB', 'SBIN', 'TATASTEEL'):
            days = read_days(sym)
            if len(days) < 30:
                continue
            for d in range(len(days) - 12, len(days)):
                e = engine()
                e.load_historical_candles('X', [c for b in days[d - 4:d] for c in b])
                st = e.states['X']
                today = days[d][0].at.date()
                for c in days[d]:
                    for px in ((c.open, c.low, c.high, c.close) if c.close >= c.open else (c.open, c.high, c.low, c.close)):
                        e.process_tick('X', Tick('X', px, c.at + timedelta(seconds=30)))
                        o = st.opportunity
                        side = ((o.trade or {}).get('side') if o else None)
                        if side not in ('LONG', 'SHORT'):
                            continue
                        gate = _smc_after_structure_break({'structure_break': _break_dict(o.recent_structure)},
                                                          side, today.isoformat(), sim=False)
                        want = 'BULLISH' if side == 'LONG' else 'BEARISH'
                        full = st.structure.shown_breaks()
                        lit = any(b['bias'] == want and b['time'].date() == today
                                  and b['time'].strftime('%H:%M') >= '09:30'
                                  and not any(x['bias'] != want and x['time'] > b['time'] for x in full)
                                  for b in full)
                        self.assertEqual(gate, lit, (sym, c.at, side))
                        checked += 1
                        passed += gate
                    e.process_candle('X', c)
        self.assertGreater(checked, 500)
        self.assertGreater(passed, 0)



class CompactSmcCache(unittest.TestCase):
    """The 90-day seed cache: one compact line per symbol, written and read one symbol at a time (memory), replaced
    atomically (several scanners), old days pruned (disk), and a refused range logged and counted (requests)."""

    def test_round_trip_is_exact(self):
        import tempfile
        from radar import service
        cs = walk(400, 91)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'smc.jsonl'
            w = service.SmcCacheWriter(path)
            w.add('NSE:A-EQ', cs)
            w.add('NSE:B-EQ', [])                       # empty: never written
            w.commit()
            got = dict(service.iter_smc_cache(path))
            self.assertEqual(set(got), {'NSE:A-EQ'})
            self.assertEqual([(c.at, c.open, c.high, c.low, c.close, c.volume) for c in got['NSE:A-EQ']],
                             [(c.at, c.open, c.high, c.low, c.close, c.volume) for c in cs])
            self.assertEqual(got['NSE:A-EQ'][0].at.utcoffset(), timedelta(hours=5, minutes=30))
            # a second writer keeps the symbols it does not rewrite; no temporary file is left behind
            w2 = service.SmcCacheWriter(path)
            w2.add('NSE:C-EQ', cs[:10])
            w2.commit()
            self.assertEqual(service.smc_cache_symbols(path), {'NSE:A-EQ', 'NSE:C-EQ'})
            self.assertEqual(sorted(p.name for p in Path(d).iterdir() if not p.name.endswith('.lock')), ['smc.jsonl'])
            # only the wanted symbols are parsed
            self.assertEqual([s for s, _ in service.iter_smc_cache(path, only={'NSE:C-EQ'})], ['NSE:C-EQ'])

    def test_a_truncated_line_is_not_cached_and_is_not_carried_over(self):
        import tempfile
        from radar import service
        cs = walk(50, 95)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'smc.jsonl'
            w = service.SmcCacheWriter(path)
            w.add('NSE:A-EQ', cs)
            w.add('NSE:B-EQ', cs)
            w.commit()
            text = path.read_text()
            path.write_text(text[:-40])                       # the last line (B) cut short: a crashed copy
            self.assertEqual(service.smc_cache_symbols(path), {'NSE:A-EQ'})   # B is fetched again
            w2 = service.SmcCacheWriter(path)
            w2.add('NSE:C-EQ', cs)
            w2.commit()
            self.assertEqual(service.smc_cache_symbols(path), {'NSE:A-EQ', 'NSE:C-EQ'})
            self.assertEqual(set(dict(service.iter_smc_cache(path))), {'NSE:A-EQ', 'NSE:C-EQ'})

    def test_two_writers_keep_each_others_symbols(self):
        import tempfile
        from radar import service
        cs = walk(50, 96)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'smc.jsonl'
            w1, w2 = service.SmcCacheWriter(path), service.SmcCacheWriter(path)   # two scanners at once
            w1.add('NSE:A-EQ', cs)
            w2.add('NSE:B-EQ', cs)
            w1.commit()
            w2.commit()
            self.assertEqual(service.smc_cache_symbols(path), {'NSE:A-EQ', 'NSE:B-EQ'})

    def test_the_fetch_fallback_keeps_other_scanners_symbols(self):
        import tempfile
        from radar import service
        from datetime import date as _d
        cs = walk(300, 97)
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(service, 'ROOT', Path(d)), \
                unittest.mock.patch.object(service, 'smc_cache_path', return_value=Path(d) / 'c.jsonl'), \
                unittest.mock.patch.object(service, 'baseline_history', return_value=cs):
            w = service.SmcCacheWriter(Path(d) / 'c.jsonl')
            w.add('NSE:OTHER-EQ', cs)                          # another owner's scanner cached its stock
            w.commit()
            e = SMCEngine([Instrument('NSE:X-EQ'), Instrument('NSE:Y-EQ')], dict(CFG))
            self.assertEqual(service.load_smc_history(None, e, _d(2026, 3, 1), dict(CFG)), 2)   # cache: 0/2 -> fetch
            self.assertEqual(service.smc_cache_symbols(Path(d) / 'c.jsonl'), {'NSE:OTHER-EQ', 'NSE:X-EQ', 'NSE:Y-EQ'})

    def test_legacy_file_is_still_readable(self):
        import json as _json, tempfile
        from radar import service
        cs = walk(5, 92)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'old.json'
            path.write_text(_json.dumps({'NSE:A-EQ': [{'at': c.at.isoformat(), 'open': c.open, 'high': c.high,
                                                       'low': c.low, 'close': c.close, 'volume': c.volume} for c in cs],
                                         'NSE:B-EQ': []}))
            got = dict(service.iter_smc_cache(path))
            self.assertEqual(list(got), ['NSE:A-EQ'])
            self.assertEqual(got['NSE:A-EQ'][-1].close, cs[-1].close)

    def test_engine_load_equals_a_direct_load(self):
        import tempfile
        from radar import service
        from datetime import date as _d
        cs = walk(900, 93)
        with tempfile.TemporaryDirectory() as d, \
                unittest.mock.patch.object(service, 'smc_cache_path', return_value=Path(d) / 'c.jsonl'), \
                unittest.mock.patch.object(service, 'ROOT', Path(d)):
            w = service.SmcCacheWriter(Path(d) / 'c.jsonl')
            w.add('X', cs)
            w.commit()
            a, b = engine(), engine()
            self.assertEqual(service.load_smc_history(None, a, _d(2026, 1, 20), dict(CFG)), 1)
            b.load_historical_candles('X', cs)
            sa, sb = a.states['X'], b.states['X']
            self.assertEqual(sa.structure.shown_breaks(), sb.structure.shown_breaks())
            self.assertEqual((sa.structure.top, sa.structure.atr200), (sb.structure.top, sb.structure.atr200))
            self.assertEqual(len(sa.candles), 150)       # the engine keeps the buffer, not the seed

    def test_old_caches_are_pruned(self):
        import tempfile, os as _os, time as _time
        from radar import service
        from datetime import date as _d
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(service, 'ROOT', Path(d)):
            data = Path(d) / 'data'
            data.mkdir()
            names = ['smc_history_2026-12-10_5m.json', 'smc_history_2026-12-14_5m.jsonl',
                     'smc_history_2026-12-16_5m.jsonl', 'smc_history_2026-12-18_1m.jsonl',
                     'smc_history_2026-12-18_5m.jsonl.123.4.tmp', 'smc_history_2026-12-18_5m.jsonl.9.9.tmp',
                     'baselines_2026-12-01_5m.json']
            for n in names:
                (data / n).write_text('x')
            old = _time.time() - 7 * 3600
            _os.utime(data / 'smc_history_2026-12-18_5m.jsonl.123.4.tmp', (old, old))
            self.assertEqual(service.prune_smc_cache(_d(2026, 12, 18), keep_days=3), 3)
            self.assertEqual(sorted(p.name for p in data.iterdir()),
                             sorted(['smc_history_2026-12-16_5m.jsonl', 'smc_history_2026-12-18_1m.jsonl',
                                     'smc_history_2026-12-18_5m.jsonl.9.9.tmp', 'baselines_2026-12-01_5m.json']))

    def test_a_refused_range_is_logged_and_counted(self):
        from radar import service
        from radar.fyers import ApiInputError
        from datetime import date as _d
        calls = []

        class A:
            def history(self, sym, res, frm, to):
                calls.append((frm, to))
                if to - frm > 60 * 86400:
                    raise ApiInputError('range too large')
                return []
        before = dict(service.SMC_SEED_STATS)
        frm = service.market_dt(_d(2026, 9, 19), '09:15')
        to = service.market_dt(_d(2026, 12, 18), '09:15')
        service._smc_seed_history(A(), 'NSE:X-EQ', '5', frm, to)
        self.assertEqual(len(calls), 3)                 # the refused full range + two 50-day windows
        self.assertEqual(service.SMC_SEED_STATS['requests'] - before['requests'], 3)
        self.assertEqual(service.SMC_SEED_STATS['split_symbols'] - before['split_symbols'], 1)



class CombinedWithRvolCatchUp(unittest.TestCase):
    """The RVOL fix's restart catch-up (SmcCatchUp -> merge_bars_into_smc) and the SMC fixes together."""

    def test_catchup_merge_keeps_live_equal_to_full_history_and_never_reads_the_cache(self):
        import tempfile
        from radar import service
        from datetime import date as _d
        cs = walk(75 * 12, 101)
        today = cs[-75].at.date()
        prior, todays = cs[:-75], cs[-75:]
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(service, 'ROOT', Path(d)), \
                unittest.mock.patch.object(service, 'smc_cache_path', return_value=Path(d) / 'c.jsonl'):
            w = service.SmcCacheWriter(Path(d) / 'c.jsonl')
            w.add('X', prior)
            w.commit()
            a = engine()
            service.load_smc_history(None, a, today, dict(CFG))
            for c in todays[40:60]:                          # a restart at bar 40: live bars from then on
                a.process_candle('X', c)
            with unittest.mock.patch.object(service, 'iter_smc_cache', side_effect=AssertionError('cache re-read')):
                service.merge_bars_into_smc(a, 'X', todays[:60])     # the catch-up: today's official bars
        b = engine()
        b.load_historical_candles('X', prior)
        for c in todays[:60]:
            b.process_candle('X', c)
        sa, sb = a.states['X'], b.states['X']
        self.assertEqual([c.at for c in sa.candles], [c.at for c in sb.candles])
        self.assertEqual(sa.structure.shown_breaks(), sb.structure.shown_breaks())
        self.assertEqual((sa.structure.top, sa.structure.bottom, sa.structure.atr200),
                         (sb.structure.top, sb.structure.bottom, sb.structure.atr200))
        self.assertEqual([(o.time, o.mitigated) for o in sa.order_blocks], [(o.time, o.mitigated) for o in sb.order_blocks])

    def test_official_bar_after_an_outage_is_not_counted_twice(self):
        e = engine()
        cs = walk(400, 102)
        e.load_historical_candles('X', cs[:300])
        for c in cs[300:310]:
            e.process_candle('X', c)
        st = e.states['X']
        gap_bar = cs[310]
        live = Candle(gap_bar.at, gap_bar.open, gap_bar.high, gap_bar.low, gap_bar.close, 400)   # from its 1st tick
        e.add_unbarred_volume('X', gap_bar.at, 1000)     # outage volume: 700 in missing bars + 300 early in the bar
        e.process_candle('X', live)
        official = Candle(gap_bar.at, gap_bar.open, gap_bar.high, gap_bar.low, gap_bar.close, 700)
        before = sum(c.volume for c in st.candles if c.at.date() == gap_bar.at.date()) + sum(v for _, v in st.unbarred)
        self.assertEqual(e.reconcile_official('X', [official]), 1)
        after = sum(c.volume for c in st.candles if c.at.date() == gap_bar.at.date()) + sum(v for _, v in st.unbarred)
        self.assertEqual(after, before)                  # the day's total is unchanged: 300 moved, not added
        self.assertEqual(st.unbarred, [(gap_bar.at, 700.0)])
        self.assertEqual(e.reconcile_official('X', [official]), 0)   # idempotent: a second copy changes nothing


class OfficialBarsAroundAnOutage(unittest.TestCase):
    """The builder books an outage's whole volume - the TAIL of the bar it started in, the bars it covered and the
    head of the first bar after it - as unbarred at the first bar after the gap. Official copies of the bar before
    the outage and of the bar after it must move their extra volume out of that entry, in any order, never below 0;
    an official correction of a bar not next to an outage is a real correction and touches no entry."""

    def _setup(self):
        e = engine()
        cs = walk(400, 103)
        e.load_historical_candles('X', cs[:300])
        for c in cs[300:309]:
            e.process_candle('X', c)
        t0, t1, t2 = cs[309], cs[310], cs[311]              # t0: outage starts in it; t1: missed; t2: after
        live0 = Candle(t0.at, t0.open, t0.high, t0.low, t0.close, 400)
        live2 = Candle(t2.at, t2.open, t2.high, t2.low, t2.close, 300)
        e.process_candle('X', live0)
        e.add_unbarred_volume('X', t2.at, 50 + 600 + 100)  # tail of t0 + all of t1 + head of t2
        e.process_candle('X', live2)
        off0 = Candle(t0.at, t0.open, t0.high, t0.low, t0.close, 450)
        off2 = Candle(t2.at, t2.open, t2.high, t2.low, t2.close, 400)
        return e, e.states['X'], off0, off2, cs

    def total(self, st, day):
        return sum(c.volume for c in st.candles if c.at.date() == day) + sum(v for _, v in st.unbarred)

    def test_pre_outage_bar_then_post(self):
        e, st, off0, off2, cs = self._setup()
        want = self.total(st, off0.at.date())                # the builder's day total is exact
        e.reconcile_official('X', [off0])
        self.assertEqual(self.total(st, off0.at.date()), want)
        e.reconcile_official('X', [off2])
        self.assertEqual(self.total(st, off0.at.date()), want)
        self.assertEqual(st.unbarred, [(off2.at, 600.0)])    # what is left is the missed bar t1

    def test_both_in_one_call_and_reverse_order(self):
        for order in ([1, 0], [0, 1]):
            e, st, off0, off2, cs = self._setup()
            want = self.total(st, off0.at.date())
            bars = [off0, off2]
            e.reconcile_official('X', [bars[i] for i in order])
            self.assertEqual(self.total(st, off0.at.date()), want, order)

    def test_pre_outage_bar_corrected_while_the_outage_is_still_running(self):
        """The live order: the bar the outage started in is closed and corrected (its official copy has the tail)
        BEFORE the outage ends and the builder books the outage's volume."""
        e = engine()
        cs = walk(400, 104)
        e.load_historical_candles('X', cs[:300])
        for c in cs[300:309]:
            e.process_candle('X', c)
        st = e.states['X']
        t0, t2 = cs[309], cs[311]
        e.process_candle('X', Candle(t0.at, t0.open, t0.high, t0.low, t0.close, 400))
        want = self.total(st, t0.at.date()) + 50 + 600 + 100 + 300     # the exact day total at the end
        e.reconcile_official('X', [Candle(t0.at, t0.open, t0.high, t0.low, t0.close, 450)])   # tail 50 arrives
        e.add_unbarred_volume('X', t2.at, 50 + 600 + 100)                # the outage ends: booked incl. the tail
        e.process_candle('X', Candle(t2.at, t2.open, t2.high, t2.low, t2.close, 300))
        self.assertEqual(self.total(st, t0.at.date()), want)
        e.reconcile_official('X', [Candle(t2.at, t2.open, t2.high, t2.low, t2.close, 400)])
        self.assertEqual(self.total(st, t0.at.date()), want)
        self.assertEqual(st.unbarred, [(t2.at, 600.0)])

    def test_never_negative_and_unrelated_bars_are_real_corrections(self):
        e, st, off0, off2, cs = self._setup()
        big = Candle(off0.at, off0.open, off0.high, off0.low, off0.close, 10_000)
        e.reconcile_official('X', [big])
        self.assertTrue(all(v >= 0 for _, v in st.unbarred))
        e2, st2, _, _, cs2 = self._setup()
        early = st2.candles[-6]                              # a bar well before the outage
        before = list(st2.unbarred)
        e2.reconcile_official('X', [Candle(early.at, early.open, early.high, early.low, early.close, early.volume + 77)])
        self.assertEqual(st2.unbarred, before)


if __name__ == '__main__':
    unittest.main()
