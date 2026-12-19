"""SMC fidelity fixes (audit S-A1, S-A2, S-A7 label, S-A8 retirement, S-B4, S-B5, structure-gate data).

The reference throughout is the repo's own LuxAlgo port (`radar.smc_luxalgo` batch detectors) run ONCE over
the full candle history - what a chart draws. The engine must hold exactly that, however it was fed.

Real-candle tests read 5-minute history from `data/history_5m/{older,recent}/NSE_<SYM>-EQ.csv.gz` (or the
directory named by SMC_HISTORY_DIR) and are skipped where it is absent.
"""
import csv
import gzip
import os
import random
import unittest
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from radar import smc_luxalgo as lx
from radar.models import Candle, Instrument, SMCOrderBlock, SMCPivot, SMCStructure, SMCZone, Tick
from radar.smc_engine import (SMCEngine, derive_smc_trade_plan, latest_break, opportunity_structure_fields,
                              structure_gate_data, calculate_smc_score_with_breakdown)

IST = timezone(timedelta(hours=5, minutes=30))
# the owner-gated switches ON: this file tests the new behaviour (test_smc_switches_off.py: OFF = before)
CFG = {'smc_faithful_detectors': True, 'smc_incremental_structure': True, 'smc_luxalgo_ob_freshness': True}


def walk(n, seed, start=datetime(2026, 1, 5, 9, 15, tzinfo=IST), px=1000.0, vol=0.004):
    """A random-walk session series: 75 five-minute bars a day."""
    rng, out, day, k = random.Random(seed), [], start, 0
    while len(out) < n:
        at = day + timedelta(minutes=5 * k)
        o = px
        c = max(1.0, o * (1 + rng.gauss(0, vol)))
        h, l = max(o, c) * (1 + abs(rng.gauss(0, vol / 2))), min(o, c) * (1 - abs(rng.gauss(0, vol / 2)))
        out.append(Candle(at=at, open=round(o, 2), high=round(h, 2), low=round(l, 2), close=round(c, 2),
                          volume=1000 + rng.randrange(5000)))
        px = c
        k += 1
        if k == 75:
            k, day = 0, day + timedelta(days=1)
    return out


def engine(sym='X'):
    return SMCEngine([Instrument(sym, daily_atr_pct=2.0)], dict(CFG))


def piv(p):
    return None if p is None else (p.level, p.time)


def brk_key(b, cs=None):
    return (b['time'] if 'time' in b else cs[b['index']].at, b['bias'], b['kind'], b['level'])


def ob_key(b):
    return (b.time, b.bias, b.high, b.low, b.mitigated)


class IncrementalEqualsBatch(unittest.TestCase):
    """The incremental trackers hold, after every candle, exactly what the batch detectors report for the
    candles fed so far."""

    def test_pivots_breaks_and_order_blocks_bar_by_bar(self):
        for seed, size in ((1, 5), (2, 5), (3, 20), (4, 50)):
            cs = walk(420, seed)
            st = lx.StructureState(swing_size=size, internal_size=5)
            for t, c in enumerate(cs):
                st.update(c)
                if t % 7 and t != len(cs) - 1:
                    continue
                pre = cs[:t + 1]
                hi, lo = lx.pivots(pre, size)
                self.assertEqual((piv(st.swing.last_high), piv(st.swing.last_low)), (piv(hi), piv(lo)), (seed, t))
                ref = [brk_key(b, pre) for b in lx.structure_breaks(pre, size)]
                self.assertEqual([brk_key(b) for b in st.swing.breaks], ref[-st.swing.max_breaks:], (seed, t))
                self.assertEqual([ob_key(b) for b in st.swing.blocks],
                                 [ob_key(b) for b in lx.order_blocks(pre, size)], (seed, t))

    def test_copy_is_independent(self):
        cs = walk(300, 9)
        a = lx.StructureState()
        for c in cs[:200]:
            a.update(c)
        b = a.copy()
        for c in cs[200:]:
            b.update(c)
        ref = lx.StructureState()
        for c in cs[:200]:
            ref.update(c)
        self.assertEqual([brk_key(x) for x in a.swing.breaks], [brk_key(x) for x in ref.swing.breaks])
        self.assertEqual([ob_key(x) for x in a.internal.blocks], [ob_key(x) for x in ref.internal.blocks])
        self.assertEqual(a.count, 200)
        self.assertEqual(b.count, 300)


class EngineStructureIsFullHistory(unittest.TestCase):
    def _check(self, e, hist, where):
        st = e.states['X']
        hi, lo = lx.pivots(hist, 50)
        self.assertEqual((piv(st.swing_high), piv(st.swing_low)), (piv(hi), piv(lo)), where)
        ref = [brk_key(b, hist) for b in lx.structure_breaks(hist, 50)]
        got = [(s.time, s.bias, s.structure_type, s.level) for s in st.structures if not s.internal]
        self.assertEqual(got, ref[-len(got):] if got else [], where)
        self.assertEqual(st.trend, ref[-1][1] if ref else 'NEUTRAL', where)
        if ref:
            self.assertTrue(got, where)                    # the latest swing break is always listed...
            last_swing = max((s for s in st.structures if not s.internal), key=lambda s: s.time)
            self.assertEqual((last_swing.time, last_swing.bias, last_swing.structure_type, last_swing.level),
                             ref[-1], where)

    def test_seeded_from_full_history_then_bar_by_bar(self):
        for seed in (11, 12, 13):
            cs = walk(700, seed)
            e = engine()
            e.load_historical_candles('X', cs[:400])           # more than the 150-candle buffer
            self.assertEqual(len(e.states['X'].candles), 150)  # the buffer cap stays
            self._check(e, cs[:400], (seed, 'seed'))
            for t in range(400, 700):
                e.process_candle('X', cs[t])
                if t % 5 == 0:
                    self._check(e, cs[:t + 1], (seed, t))

    def test_restart_equals_continuous(self):
        cs = walk(650, 21)
        cont = engine()
        cont.load_historical_candles('X', cs[:300])
        for t in range(300, 650):
            cont.process_candle('X', cs[t])
            if t in (310, 449, 451, 600, 649):
                fresh = engine()
                fresh.load_historical_candles('X', cs[:t + 1])        # a restart handed the same history
                a, b = cont.states['X'], fresh.states['X']
                self.assertEqual((piv(a.swing_high), piv(a.swing_low), a.trend),
                                 (piv(b.swing_high), piv(b.swing_low), b.trend), t)
                self.assertEqual((a.swing_high and a.swing_high.is_strong, a.swing_low and a.swing_low.is_strong),
                                 (b.swing_high and b.swing_high.is_strong, b.swing_low and b.swing_low.is_strong), t)
                self.assertEqual(a.structures, b.structures, t)
                self.assertEqual([ob_key(x) for x in a.order_blocks], [ob_key(x) for x in b.order_blocks], t)

    def test_reseed_from_the_buffer_keeps_the_history(self):
        # radar.service re-seeds with `buffer + new bars` (restart restore, late start, under-seed top-up).
        # That list starts at the trimmed buffer's first candle; the structure must NOT start blind there.
        cs = walk(600, 31)
        e = engine()
        e.load_historical_candles('X', cs[:450])
        for c in cs[450:500]:
            e.process_candle('X', c)
        st = e.states['X']
        merged = list(st.candles) + cs[500:520]                         # as merge_bars_into_smc builds it
        e.load_historical_candles('X', merged)
        self._check(e, cs[:520], 'merge')
        for c in cs[520:600]:
            e.process_candle('X', c)
        self._check(e, cs[:600], 'after merge')
        # an unrelated / longer history is taken whole (starts fresh)
        other = walk(260, 99)
        e.load_historical_candles('X', other)
        self._check(e, other, 'fresh history')

    def test_buffer_assigned_directly_is_seeded_from_what_it_holds(self):
        cs = walk(150, 41)
        e = engine()
        st = e.states['X']
        st.candles = list(cs)
        st.trailing_high, st.trailing_low = max(c.high for c in cs), min(c.low for c in cs)
        e._analyze_symbol(st)
        self._check(e, cs, 'direct')

    def test_state_is_small(self):
        cs = walk(900, 51)
        e = engine()
        e.load_historical_candles('X', cs)
        s = e.states['X'].structure
        self.assertLessEqual(len(s.swing.win), 51)
        self.assertLessEqual(len(s.internal.win), 6)
        self.assertLessEqual(len(s.swing.breaks) + len(s.internal.breaks), 80)
        self.assertLessEqual(len(s.swing.blocks) + len(s.internal.blocks), 20)


# ----------------------------------------------------------------------------------------- real candles
def _history_dir():
    for p in (os.environ.get('SMC_HISTORY_DIR'), Path(__file__).resolve().parents[1] / 'data' / 'history_5m'):
        if p and Path(p).is_dir():
            return Path(p)
    return None


def read_days(sym):
    root = _history_dir()
    by, seen = defaultdict(list), set()
    for sub in ('older', 'recent'):
        p = root / sub / f'NSE_{sym}-EQ.csv.gz'
        if not p.exists():
            continue
        with gzip.open(p, 'rt') as f:
            for r in csv.reader(f):
                if r[0] in seen or not r[0].isdigit():
                    continue
                seen.add(r[0])
                dt = datetime.fromtimestamp(int(r[0]), IST)
                hm = dt.hour * 60 + dt.minute
                if 555 <= hm <= 925 and hm % 5 == 0:
                    by[dt.date()].append(Candle(at=dt, open=float(r[1]), high=float(r[2]), low=float(r[3]),
                                                close=float(r[4]), volume=int(float(r[5]))))
    return [sorted(b, key=lambda c: c.at) for d, b in sorted(by.items()) if len(b) >= 73]


def reference_by_bar(hist, size=50):
    """What the batch detector says at the close of every bar of `hist`, from ONE pass over the whole list
    (the detector is causal: a pivot is known `size` bars after its bar, a break on its own bar)."""
    pivs = [(idx + size, idx, kind) for idx, kind in lx._pivot_events(hist, size)]
    brks = list(lx.structure_breaks(hist, size))
    out, hi, lo, last, pi, bi = [], None, None, None, 0, 0
    for t in range(len(hist)):
        while pi < len(pivs) and pivs[pi][0] <= t:
            _, idx, kind = pivs[pi]
            if kind == 'HIGH':
                hi = (hist[idx].high, hist[idx].at)
            else:
                lo = (hist[idx].low, hist[idx].at)
            pi += 1
        while bi < len(brks) and brks[bi]['index'] <= t:
            last = brk_key(brks[bi], hist)
            bi += 1
        out.append((hi, lo, last[1] if last else 'NEUTRAL', last))
    return out, brks


def live_replay(days, seed_sessions=4, first=None, sessions=40):
    """Replay the way live runs: a NEW engine each morning, seeded with the prior sessions, then today's
    bars appended one by one. Yields (day_index, hist, engine, bar_index_in_hist) at every bar close."""
    first = seed_sessions if first is None else first
    for d in range(first, min(len(days), first + sessions)):
        seed = [c for b in days[d - seed_sessions:d] for c in b]
        e = engine()
        e.load_historical_candles('X', seed)
        hist = list(seed)
        for c in days[d]:
            e.process_candle('X', c)
            hist.append(c)
            yield d, hist, e, len(hist) - 1


@unittest.skipUnless(_history_dir(), 'no 5-minute history on disk')
class RealCandles(unittest.TestCase):
    SYMS = ('RELIANCE', 'HDFCBANK', 'INFY', 'SBIN', 'TATASTEEL', 'ABB', 'DIXON', 'NTPC')

    def test_live_style_replay_matches_the_full_history_detector(self):
        tot = defaultdict(int)
        stocks = 0
        for sym in self.SYMS:
            days = read_days(sym)
            if len(days) < 60:
                continue
            stocks += 1
            first = len(days) - 45
            ref, ref_breaks, cur_day = None, None, None
            for d, hist, e, t in live_replay(days, first=first, sessions=44):
                if d != cur_day:
                    cur_day = d
                    full = [c for b in days[d - 4:d + 1] for c in b]
                    ref, ref_breaks = reference_by_bar(full)
                    seed_len = len(full) - len(days[d])
                    for b in ref_breaks:                    # the full chart's swing breaks made TODAY
                        if b['index'] >= seed_len:
                            tot['chart ' + b['bias']] += 1
                    # what was already on the chart before today's first bar
                    seen_today = {(full[b['index']].at, b['bias']) for b in ref_breaks if b['index'] < seed_len}
                    latest_seen = max((k[0] for k in seen_today), default=None)
                st = e.states['X']
                hi, lo, trend, last = ref[t]
                tot['bars'] += 1
                tot['swing high ok'] += piv(st.swing_high) == hi
                tot['swing low ok'] += piv(st.swing_low) == lo
                tot['trend ok'] += st.trend == trend
                sw = [s for s in st.structures if not s.internal]
                got = max(sw, key=lambda s: s.time) if sw else None
                tot['last swing break ok'] += ((got.time, got.bias, got.structure_type, got.level)
                                               if got else None) == last
                for s in sw:
                    k = (s.time, s.bias)
                    if k in seen_today:
                        continue
                    seen_today.add(k)
                    tot['engine ' + s.bias] += 1
                    tot['back-dated'] += s.time != hist[t].at                        # not on its own bar
                    tot['older than one already recorded'] += (latest_seen is not None and s.time < latest_seen)
                    latest_seen = s.time if latest_seen is None else max(latest_seen, s.time)
        self.assertGreaterEqual(stocks, 6)
        self.assertGreaterEqual(tot['bars'], 6 * 40 * 70)
        for k in ('swing high ok', 'swing low ok', 'trend ok', 'last swing break ok'):
            self.assertGreaterEqual(tot[k] / tot['bars'], 0.99, (k, dict(tot)))
        self.assertEqual(tot['back-dated'], 0, dict(tot))
        self.assertEqual(tot['older than one already recorded'], 0, dict(tot))
        # the engine records the chart's swing breaks, both ways - no bearish skew
        self.assertEqual((tot['engine BULLISH'], tot['engine BEARISH']),
                         (tot['chart BULLISH'], tot['chart BEARISH']), dict(tot))
        self.assertGreater(tot['engine BULLISH'], 0)
        self.assertLess(max(tot['engine BULLISH'], tot['engine BEARISH']) /
                        max(1, min(tot['engine BULLISH'], tot['engine BEARISH'])), 2.0, dict(tot))

    def test_abb_15_dec_2025_phantom_bearish_breaks_are_gone(self):
        days = [b for b in read_days('ABB')]
        idx = next((i for i, b in enumerate(days) if b[0].at.strftime('%Y-%m-%d') == '2025-12-15'), None)
        if idx is None or idx < 2 or days[idx - 2][0].at.strftime('%Y-%m-%d') != '2025-12-11':
            self.skipTest('ABB 2025-12-11..15 not in the history on disk')
        seed = days[idx - 2] + days[idx - 1]                     # 11 and 12 Dec: the 150-candle seed
        e = engine()
        e.load_historical_candles('X', seed)
        seen = set()
        for c in days[idx]:
            e.process_candle('X', c)
            seen |= {(s.time.strftime('%m-%d %H:%M'), s.bias, s.structure_type, s.level)
                     for s in e.states['X'].structures if not s.internal}
        full = seed + days[idx]
        chart = {(full[b['index']].at.strftime('%m-%d %H:%M'), b['bias'], b['kind'], b['level'])
                 for b in lx.structure_breaks(full, 50)}
        self.assertEqual(seen, chart)
        self.assertEqual(chart, {('12-12 09:15', 'BULLISH', 'BOS', 5254.5)})
        for phantom in ('12-15 10:40', '12-15 10:25', '12-15 10:10'):
            self.assertFalse([s for s in seen if s[0] == phantom], phantom)
        self.assertEqual(e.states['X'].trend, 'BULLISH')


# ----------------------------------------------------------------------------------------- order blocks
def flat(n, px=100.0, start=datetime(2026, 1, 5, 9, 15, tzinfo=IST)):
    return [Candle(at=start + timedelta(minutes=5 * i), open=px, high=px + 0.2, low=px - 0.2, close=px,
                   volume=1000) for i in range(n)]


class FreshOrderBlockIsLuxAlgoOnly(unittest.TestCase):
    def _state(self):
        e = engine()
        st = e.states['X']
        st.candles = flat(120)
        st.trailing_high, st.trailing_low = 110.0, 90.0
        st.swing_high = SMCPivot(110.0, st.candles[10].at, 10, 'HIGH')
        st.swing_low = SMCPivot(98.0, st.candles[20].at, 20, 'LOW')
        return e, st

    def test_block_younger_than_20_bars_can_be_fresh(self):
        e, st = self._state()
        made = st.candles[-3]                                  # the block's own candle, 3 bars ago
        ob = SMCOrderBlock(high=100.2, low=99.8, time=made.at, bias='BULLISH', block_type='SWING',
                           body_high=100.0, body_low=99.9)
        st.order_blocks = [ob]
        e._update_opportunity(st, 100.0)                       # price inside the block
        self.assertFalse(ob.mitigated)                         # legacy pass called it used by its own candle
        plan = derive_smc_trade_plan(st, SMCZone('DISCOUNT', 104.0, 98.0), 100.0, e.config)
        self.assertTrue(plan['in_fresh_ob'])

    def test_tick_through_the_far_edge_kills_it_for_good(self):
        e, st = self._state()
        ob = SMCOrderBlock(high=100.2, low=99.8, time=st.candles[-30].at, bias='BULLISH', block_type='SWING',
                           body_high=100.0, body_low=99.9)
        st.order_blocks = [ob]
        e._update_opportunity(st, 99.7)                        # traded below the block's low
        self.assertTrue(ob.mitigated)
        e._update_opportunity(st, 100.0)                       # back inside: still dead
        self.assertTrue(ob.mitigated)
        bear = SMCOrderBlock(high=100.2, low=99.8, time=st.candles[-30].at, bias='BEARISH', block_type='SWING',
                             body_high=100.0, body_low=99.9)
        st.order_blocks = [bear]
        e._update_opportunity(st, 100.1)                       # inside, below its high: alive
        self.assertFalse(bear.mitigated)
        e._update_opportunity(st, 100.3)
        self.assertTrue(bear.mitigated)

    def test_traded_through_block_stays_dead_after_20_more_bars_and_young_blocks_exist(self):
        checked = young_fresh = 0
        for seed in (61, 62, 63, 64):
            cs = walk(520, seed)
            e = engine()
            e.load_historical_candles('X', cs[:300])
            dead_since = {}
            for t in range(300, 520):
                e.process_candle('X', cs[t])
                e.process_tick('X', Tick('X', cs[t].close, cs[t].at + timedelta(minutes=5)))
                st = e.states['X']
                now = {(b.time, b.bias): b for b in st.order_blocks}
                for k, b in now.items():
                    if b.mitigated:
                        dead_since.setdefault(k, t)
                    else:
                        self.assertNotIn(k, dead_since, (seed, t, k))     # never fresh again
                        age = sum(1 for c in st.candles if c.at > b.time)
                        young_fresh += age < 20
                    if b.mitigated and t - dead_since[k] >= 20:
                        checked += 1
        self.assertGreater(checked, 20)
        self.assertGreater(young_fresh, 20)

    def test_legacy_detectors_keep_the_legacy_pass(self):
        e, st = self._state()
        e.config['smc_faithful_detectors'] = False
        ob = SMCOrderBlock(high=100.2, low=99.8, time=st.candles[-3].at, bias='BULLISH', block_type='SWING',
                           body_high=100.0, body_low=99.9)
        st.order_blocks = [ob]
        e._update_opportunity(st, 100.0)
        self.assertTrue(ob.mitigated)


# ----------------------------------------------------------------------------------------- equal levels
class EqualLevelsAreRetired(unittest.TestCase):
    def test_retire_traded_through(self):
        cs = flat(10)
        t = [c.at for c in cs]
        eqh = [(t[2], 100.5), (t[4], 101.0)]
        cs[6] = Candle(at=t[6], open=100, high=100.7, low=99.8, close=100.1, volume=1)   # takes out 100.5
        self.assertEqual(lx.retire_traded_through(eqh, cs, 'HIGH'), [(t[4], 101.0)])
        eql = [(t[2], 99.5), (t[4], 99.0)]
        cs[7] = Candle(at=t[7], open=100, high=100.2, low=99.3, close=100.1, volume=1)   # takes out 99.5
        self.assertEqual(lx.retire_traded_through(eql, cs, 'LOW'), [(t[4], 99.0)])

    def test_the_sweep_candle_itself_still_sees_the_level(self):
        cs = flat(10)
        t = [c.at for c in cs]
        cs[9] = Candle(at=t[9], open=100, high=100.2, low=99.3, close=100.1, volume=1)   # the latest candle sweeps
        self.assertEqual(lx.retire_traded_through([(t[2], 99.5)], cs, 'LOW'), [(t[2], 99.5)])
        cs.append(Candle(at=t[9] + timedelta(minutes=5), open=100, high=100.2, low=99.9, close=100, volume=1))
        self.assertEqual(lx.retire_traded_through([(t[2], 99.5)], cs, 'LOW'), [])

    def test_engine_never_lists_a_level_price_already_traded_through(self):
        n = listed = 0
        for seed in (71, 72, 73):
            cs = walk(500, seed, vol=0.0015)
            e = engine()
            e.load_historical_candles('X', cs[:200])
            for t in range(200, 500):
                e.process_candle('X', cs[t])
                st = e.states['X']
                if len(st.candles) < 101:
                    continue
                raw_h, raw_l = lx.equal_highs_lows(st.candles, 3, 0.1, st.atr)
                n += len(raw_h) + len(raw_l)
                listed += len(st.equal_highs) + len(st.equal_lows)
                body = st.candles[:-1]
                for at, lvl in raw_h:
                    gone = any(c.at > at and c.high > lvl for c in body)
                    if gone and sum(1 for _, x in raw_h if x == lvl) == 1:
                        self.assertNotIn(lvl, st.equal_highs)
                for at, lvl in raw_l:
                    gone = any(c.at > at and c.low < lvl for c in body)
                    if gone and sum(1 for _, x in raw_l if x == lvl) == 1:
                        self.assertNotIn(lvl, st.equal_lows)
        self.assertGreater(n, listed)            # the fixture really had traded-through levels to retire
        self.assertGreater(listed, 0)


# ----------------------------------------------------------------------------------------- one latest break
class OneLatestBreak(unittest.TestCase):
    def _state(self):
        e = engine()
        st = e.states['X']
        st.candles = flat(120)
        st.trailing_high, st.trailing_low = 104.0, 96.0
        st.swing_high = SMCPivot(104.0, st.candles[10].at, 10, 'HIGH')
        st.swing_low = SMCPivot(96.0, st.candles[20].at, 20, 'LOW')
        early, late = st.candles[50].at, st.candles[100].at
        # listed in the order FOUND, not in time order: the older swing break sits last
        st.structures = [SMCStructure('CHOCH', 'BULLISH', 100.5, late, internal=True),
                         SMCStructure('BOS', 'BEARISH', 99.0, early, internal=False)]
        return e, st

    def test_latest_by_candle_time(self):
        e, st = self._state()
        self.assertEqual(latest_break(st).bias, 'BULLISH')
        self.assertIsNone(latest_break(engine().states['X']))

    def test_swing_wins_a_tie(self):
        e, st = self._state()
        at = st.candles[100].at
        st.structures = [SMCStructure('BOS', 'BEARISH', 99.0, at, internal=False),
                         SMCStructure('CHOCH', 'BULLISH', 100.5, at, internal=True)]
        self.assertFalse(latest_break(st).internal)

    def test_score_note_and_opportunity_use_it(self):
        e, st = self._state()
        price = 97.0                                           # discount: a BULLISH latest break is aligned
        _, bd = calculate_smc_score_with_breakdown(st, price)
        self.assertEqual(bd['structure_score'], 10)
        self.assertIn('BULLISH', bd['details']['structure'])
        e._update_opportunity(st, price)
        opp = st.opportunity
        self.assertEqual(opp.recent_structure.bias, 'BULLISH')
        self.assertIn('bullish CHOCH', opp.note)
        self.assertNotIn('bearish BOS', opp.note)

    def test_engine_list_is_time_ordered_so_last_is_latest(self):
        cs = walk(600, 81)
        e = engine()
        e.load_historical_candles('X', cs[:300])
        for c in cs[300:]:
            e.process_candle('X', c)
            st = e.states['X']
            times = [s.time for s in st.structures]
            self.assertEqual(times, sorted(times))
            if st.structures:
                self.assertIs(latest_break(st), st.structures[-1])


# ----------------------------------------------------------------------------------------- stop source
class StopSourceLabel(unittest.TestCase):
    def _state(self, **kw):
        e = engine()
        st = e.states['X']
        st.candles = flat(120)
        st.atr = 0.5
        st.trailing_high, st.trailing_low = 110.0, 90.0
        st.swing_high = SMCPivot(108.0, st.candles[10].at, 10, 'HIGH')
        st.swing_low = SMCPivot(95.0, st.candles[20].at, 20, 'LOW')
        st.order_blocks = [SMCOrderBlock(high=100.5, low=99.5, time=st.candles[-30].at, bias='BULLISH',
                                         block_type='SWING', body_high=100.2, body_low=99.8)]
        return st

    ZONE = SMCZone('DISCOUNT', 101.0, 95.0)

    def test_order_block(self):
        plan = derive_smc_trade_plan(self._state(), self.ZONE, 100.0, {})
        self.assertEqual(plan['stop_source'], 'order_block')
        self.assertEqual(plan['stop'], 99.45)                  # block low - buffer: the stop is unchanged

    def test_atr_floor(self):
        plan = derive_smc_trade_plan(self._state(), self.ZONE, 100.0,
                                     {'smc_atr_stop_floor': True, 'smc_atr_stop_floor_mult': 0.5})
        self.assertEqual(plan['stop_source'], 'atr_floor')
        self.assertEqual(plan['stop'], 99.0)                   # 0.5 x daily ATR 2% below 100
        st = self._state()
        st.info.daily_atr_pct = 0.2                            # floor 0.1 < block distance: the block still sets it
        plan = derive_smc_trade_plan(st, self.ZONE, 100.0, {'smc_atr_stop_floor': True})
        self.assertEqual(plan['stop_source'], 'order_block')

    def test_liquidity(self):
        st = self._state()
        st.equal_lows = [98.0]
        plan = derive_smc_trade_plan(st, self.ZONE, 100.0,
                                     {'smc_atr_stop_floor': True, 'smc_stop_beyond_liquidity': True})
        self.assertEqual(plan['stop_source'], 'liquidity')
        self.assertEqual(plan['stop'], 94.95)                  # beyond the FARTHEST pool member (swing low 95)

    def test_structure_and_atr_without_a_block(self):
        st = self._state()
        st.order_blocks = []
        plan = derive_smc_trade_plan(st, self.ZONE, 100.0, {'smc_stop_mode': 'structure'})
        self.assertEqual(plan['stop_source'], 'structure')
        plan = derive_smc_trade_plan(st, self.ZONE, 100.0, {})
        self.assertEqual(plan['stop_source'], 'atr')

    def test_short_mirror(self):
        st = self._state()
        st.order_blocks = [SMCOrderBlock(high=100.5, low=99.5, time=st.candles[-30].at, bias='BEARISH',
                                         block_type='SWING', body_high=100.2, body_low=99.8)]
        st.swing_low = SMCPivot(92.0, st.candles[20].at, 20, 'LOW')
        z = SMCZone('PREMIUM', 108.0, 99.0)
        self.assertEqual(derive_smc_trade_plan(st, z, 100.0, {})['stop_source'], 'order_block')
        self.assertEqual(derive_smc_trade_plan(st, z, 100.0, {'smc_atr_stop_floor': True})['stop_source'],
                         'atr_floor')
        self.assertEqual(derive_smc_trade_plan(st, z, 100.0, {'smc_stop_beyond_liquidity': True})['stop_source'],
                         'liquidity')


# ----------------------------------------------------------------------------------------- zone clock
class ZoneEntryUsesTheCandleClock(unittest.TestCase):
    def test_zone_entry_is_stamped_with_candle_time(self):
        cs = walk(300, 91, start=datetime(2024, 3, 4, 9, 15, tzinfo=IST))      # long ago: a replay
        e = engine()
        e.load_historical_candles('X', cs[:200])
        for c in cs[200:]:
            e.process_tick('X', Tick('X', c.open, c.at))
            st = e.states['X']
            if st.zone_entry_time is not None:
                self.assertEqual(st.zone_entry_time.year, 2024)
                self.assertLessEqual(st.zone_entry_time, st.candles[-1].at)
            e.process_candle('X', c)
        self.assertIsNotNone(e.states['X'].zone_entry_time)

    def test_zone_entry_bonus_expires_in_a_replay(self):
        e = engine()
        st = e.states['X']
        st.candles = flat(120)
        st.trailing_high, st.trailing_low = 104.0, 96.0
        st.swing_high = SMCPivot(104.0, st.candles[10].at, 10, 'HIGH')
        st.swing_low = SMCPivot(96.0, st.candles[20].at, 20, 'LOW')
        e._update_opportunity(st, 97.0)
        self.assertEqual(st.zone_entry_time, st.candles[-1].at)
        _, fresh = calculate_smc_score_with_breakdown(st, 97.0)
        self.assertIn('Zone entry < 15min', fresh['details']['recency'])
        for c in flat(20, start=st.candles[-1].at + timedelta(minutes=5)):     # 100 minutes later, same zone
            st.candles.append(c)
        _, later = calculate_smc_score_with_breakdown(st, 97.0)
        self.assertNotIn('Zone entry', later['details']['recency'])


# ----------------------------------------------------------------------------------------- gate data
class FakeTracker:
    def __init__(self, breaks):
        self._b = breaks

    def shown_breaks(self):
        return sorted(self._b, key=lambda b: (b['time'], not b['internal']))


class StructureGateData(unittest.TestCase):
    DAY = datetime(2026, 12, 15, tzinfo=IST)

    def at(self, hhmm, day=0):
        h, m = map(int, hhmm.split(':'))
        return self.DAY + timedelta(days=day, hours=h, minutes=m)

    def b(self, hhmm, bias, internal, kind='BOS', level=100.0, day=0):
        return {'time': self.at(hhmm, day), 'bias': bias, 'kind': kind, 'level': level, 'internal': internal}

    def state(self, breaks, last='14:00'):
        st = engine().states['X']
        st.candles = [Candle(at=self.at(last), open=1, high=1, low=1, close=1, volume=1)]
        st.structure = FakeTracker(breaks)
        return st

    def test_swing_and_internal_are_reported_separately(self):
        st = self.state([self.b('10:00', 'BULLISH', False, level=101.0), self.b('11:00', 'BEARISH', True, 'CHOCH', 99.0)])
        gd = structure_gate_data(st, 'LONG')
        self.assertEqual(gd['swing_break'], {'type': 'BOS', 'bias': 'BULLISH', 'level': 101.0,
                                             'time': self.at('10:00').isoformat(), 'internal': False})
        self.assertEqual((gd['internal_break']['bias'], gd['internal_break']['internal']), ('BEARISH', True))

    def test_internal_counter_break_does_not_cancel(self):
        st = self.state([self.b('10:00', 'BULLISH', True), self.b('11:00', 'BEARISH', True)])
        gd = structure_gate_data(st, 'LONG')
        self.assertEqual(gd['aligned_break_today']['time'], self.at('10:00').isoformat())
        self.assertIsNone(structure_gate_data(st, 'SHORT')['aligned_break_today'] and None)
        self.assertEqual(structure_gate_data(st, 'SHORT')['aligned_break_today']['time'],
                         self.at('11:00').isoformat())

    def test_opposite_swing_break_cancels(self):
        st = self.state([self.b('10:00', 'BULLISH', True), self.b('11:00', 'BEARISH', False)])
        self.assertIsNone(structure_gate_data(st, 'LONG')['aligned_break_today'])
        # ...but a NEW aligned break after it counts again
        st = self.state([self.b('10:00', 'BULLISH', True), self.b('11:00', 'BEARISH', False),
                         self.b('12:00', 'BULLISH', True, level=102.0)])
        self.assertEqual(structure_gate_data(st, 'LONG')['aligned_break_today']['level'], 102.0)

    def test_most_recent_aligned_break_is_returned(self):
        st = self.state([self.b('10:00', 'BULLISH', False, level=101.0), self.b('12:30', 'BULLISH', True, level=103.0)])
        self.assertEqual(structure_gate_data(st, 'LONG')['aligned_break_today']['level'], 103.0)

    def test_only_today_from_0930(self):
        st = self.state([self.b('14:00', 'BULLISH', False, day=-1), self.b('09:25', 'BULLISH', True)])
        self.assertIsNone(structure_gate_data(st, 'LONG')['aligned_break_today'])
        st = self.state([self.b('09:30', 'BULLISH', True)])
        self.assertIsNotNone(structure_gate_data(st, 'LONG')['aligned_break_today'])

    def test_no_side_no_aligned_break(self):
        st = self.state([self.b('10:00', 'BULLISH', True)])
        self.assertIsNone(structure_gate_data(st, None)['aligned_break_today'])

    def test_opportunity_carries_the_fields(self):
        cs = walk(520, 95)
        e = engine()
        e.load_historical_candles('X', cs[:300])
        found = False
        for c in cs[300:]:
            e.process_candle('X', c)
            e.process_tick('X', Tick('X', c.close, c.at + timedelta(minutes=5)))
            opp = e.states['X'].opportunity
            if not opp:
                continue
            f = opportunity_structure_fields(opp)
            self.assertEqual(set(f), {'structure_break', 'swing_break', 'internal_break', 'aligned_break_today'})
            if f['structure_break']:
                self.assertEqual(set(f['structure_break']), {'type', 'bias', 'level', 'time', 'internal'})
                found = True
            for k in ('swing_break', 'internal_break'):
                if f[k]:
                    self.assertEqual(f[k]['internal'], k == 'internal_break')
            a = f['aligned_break_today']
            if a:
                side = (opp.trade or {}).get('side')
                self.assertEqual(a['bias'], 'BULLISH' if side == 'LONG' else 'BEARISH')
                self.assertEqual(a['time'][:10], e.states['X'].candles[-1].at.date().isoformat())
        self.assertTrue(found)


class SimulationExportsTheStructureData(unittest.TestCase):
    def test_sim_controller_dict_carries_the_new_fields(self):
        from server.sim_controller import SimulationController
        cs = walk(520, 95)
        e = engine()
        e.load_historical_candles('X', cs[:300])
        found = False
        for c in cs[300:]:
            e.process_candle('X', c)
            e.process_tick('X', Tick('X', c.close, c.at + timedelta(minutes=5)))
            opp = e.states['X'].opportunity
            if not opp:
                continue
            d = SimulationController._smc_opp_to_dict(opp)
            want = opportunity_structure_fields(opp)
            for k in ('structure_break', 'swing_break', 'internal_break', 'aligned_break_today'):
                self.assertEqual(d[k], want[k], k)
            found = found or bool(d['swing_break'])
        self.assertTrue(found)


if __name__ == '__main__':
    unittest.main()
