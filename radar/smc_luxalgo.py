"""Faithful port of the LuxAlgo 'Smart Money Concepts' [LuxAlgo] Pine v5 detectors (Issue #6).

Goal: the auto-system sees the SAME structure / order blocks / gaps / equal-levels the user reads on
the LuxAlgo chart — so "what I see = what it trades". These replicate the Pine logic rather than
approximate it. Pure and deterministic (no I/O). Candles are chronological (oldest first).

LICENSING: this file is derived from the "Smart Money Concepts [LuxAlgo]" TradingView indicator,
(C) LuxAlgo, and remains subject to LuxAlgo's licence terms for that script, which may be more restrictive
than this repository's AGPL-3.0 (they may not permit commercial use). See the NOTICE file.

Pine → Python mapping notes:
  - Pine indexes from the current bar backwards (`high[size]` = `size` bars ago). Here we index a
    chronological list from 0, and "current bar t" looks back.
  - `leg(size)` flips BEARISH when the bar `size` ago is higher than the `size` bars after it (a pivot
    high), BULLISH on the mirror. A pivot is RECORDED when the leg changes (startOfNewLeg), at the bar
    `size` back — i.e. confirmed `size` bars later, exactly like the indicator.
"""
from __future__ import annotations

from .models import Candle, SMCPivot, SMCOrderBlock, SMCFairValueGap

BEARISH_LEG = 0
BULLISH_LEG = 1
BULLISH = +1
BEARISH = -1


# --------------------------------------------------------------------------- volatility (ta.atr(200))
def running_atr(candles: list[Candle], period: int = 200) -> list[float]:
    """Per-bar RMA-style ATR series, LuxAlgo uses ta.atr(200) for volatility parsing."""
    n = len(candles)
    atr = [0.0] * n
    if n < 2:
        return atr
    prev = None
    for i in range(1, n):
        c, p = candles[i], candles[i - 1]
        tr = max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close))
        if prev is None:
            prev = tr                       # seed
        else:
            prev = (prev * (period - 1) + tr) / period   # Wilder's RMA, matches ta.atr
        atr[i] = prev
    return atr


def parsed_highs_lows(candles: list[Candle], period: int = 200):
    """LuxAlgo parsedHigh/parsedLow: on a high-volatility bar (range >= 2*ATR) the bar contributes its
    OPPOSITE extreme, so a volatile wick doesn't anchor structure/order-blocks. Returns (pH[], pL[])."""
    atr = running_atr(candles, period)
    pH, pL = [], []
    for i, c in enumerate(candles):
        high_vol = (c.high - c.low) >= (2 * atr[i]) if atr[i] else False
        pH.append(c.low if high_vol else c.high)
        pL.append(c.high if high_vol else c.low)
    return pH, pL


# --------------------------------------------------------------------------- legs & pivots
def leg_series(candles: list[Candle], size: int) -> list[int]:
    """LuxAlgo leg() per bar: BEARISH(0) / BULLISH(1), stateful (holds until the opposite pivot)."""
    n = len(candles)
    legs = [BEARISH_LEG] * n
    leg = BEARISH_LEG
    for t in range(n):
        if t >= size:
            window = candles[t - size + 1:t + 1]        # the `size` bars up to & including t
            pivot_bar = candles[t - size]
            if pivot_bar.high > max(c.high for c in window):
                leg = BEARISH_LEG
            elif pivot_bar.low < min(c.low for c in window):
                leg = BULLISH_LEG
        legs[t] = leg
    return legs


def _pivot_events(candles: list[Candle], size: int):
    """Yield (idx, kind) for each confirmed pivot: kind 'HIGH' on a bearish-leg start, 'LOW' on a
    bullish-leg start, recorded at the bar `size` back — the Pine startOfNewLeg semantics."""
    legs = leg_series(candles, size)
    for t in range(1, len(candles)):
        change = legs[t] - legs[t - 1]
        idx = t - size
        if idx < 0:
            continue
        if change == -1:
            yield idx, 'HIGH'
        elif change == +1:
            yield idx, 'LOW'


def pivots(candles: list[Candle], size: int):
    """Most recent confirmed swing high and low (LuxAlgo leg method). Replaces the symmetric fractal."""
    last_high = last_low = None
    for idx, kind in _pivot_events(candles, size):
        b = candles[idx]
        if kind == 'HIGH':
            last_high = SMCPivot(level=b.high, time=b.at, bar_index=idx, pivot_type='HIGH')
        else:
            last_low = SMCPivot(level=b.low, time=b.at, bar_index=idx, pivot_type='LOW')
    return last_high, last_low


def equal_highs_lows(candles: list[Candle], size: int, threshold_frac: float, atr_val: float):
    """EQH/EQL — consecutive same-type pivots within threshold_frac*ATR of each other (LuxAlgo uses a
    short size=3 and threshold 0.1). Returns (eqh[], eql[]) of (time, level)."""
    if atr_val <= 0:
        return [], []
    tol = threshold_frac * atr_val
    eqh, eql = [], []
    last_hi = last_lo = None
    for idx, kind in _pivot_events(candles, size):
        if kind == 'HIGH':
            lvl = candles[idx].high
            if last_hi is not None and abs(lvl - last_hi) < tol:
                eqh.append((candles[idx].at, (lvl + last_hi) / 2))
            last_hi = lvl
        else:
            lvl = candles[idx].low
            if last_lo is not None and abs(lvl - last_lo) < tol:
                eql.append((candles[idx].at, (lvl + last_lo) / 2))
            last_lo = lvl
    return eqh, eql


# --------------------------------------------------------------------------- fair value gaps
def fair_value_gaps(candles: list[Candle]) -> list[SMCFairValueGap]:
    """LuxAlgo FVG: a 3-bar imbalance WITH a momentum close and an AUTO threshold (cumulative mean of
    |bar body %| × 2) — not our old fixed 0.1%. c2 oldest, c1 middle (the mover), c0 newest."""
    n = len(candles)
    if n < 3:
        return []
    # per-bar body delta % (pine: (close-open)/(open*100)) and its running cumulative mean
    deltas = [((c.close - c.open) / (c.open * 100) if c.open else 0.0) for c in candles]
    out = []
    cum_abs = 0.0
    for i in range(n):
        cum_abs += abs(deltas[i])
        if i < 2:
            continue
        threshold = (cum_abs / (i + 1)) * 2
        c2, c1, c0 = candles[i - 2], candles[i - 1], candles[i]
        d1 = deltas[i - 1]
        if c0.low > c2.high and c1.close > c2.high and d1 > threshold:
            out.append(SMCFairValueGap(high=c0.low, low=c2.high, time=c1.at, bias='BULLISH',
                                       gap_size_pct=(c0.low - c2.high) / c2.high * 100 if c2.high else 0,
                                       filled=False, fill_percentage=0.0))
        elif c0.high < c2.low and c1.close < c2.low and -d1 > threshold:
            out.append(SMCFairValueGap(high=c2.low, low=c0.high, time=c1.at, bias='BEARISH',
                                       gap_size_pct=(c2.low - c0.high) / c0.high * 100 if c0.high else 0,
                                       filled=False, fill_percentage=0.0))
    return out[-20:]


# --------------------------------------------------------------------------- structure & order blocks
def structure_breaks(candles: list[Candle], size: int):
    """BOS / CHoCH on the swing structure (LuxAlgo displayStructure, non-internal). A bullish break =
    close crosses OVER the current pivot high; bearish = close crosses UNDER the current pivot low. The
    first break against the prior trend is a CHoCH, a continuation is a BOS. Yields dicts with
    (index, bias, kind, level, pivot_index) so order blocks can be anchored to the broken pivot."""
    legs = leg_series(candles, size)
    # track the current (latest) pivot high/low levels as price advances, Pine-style
    cur_high = cur_low = None            # (level, bar_index, crossed)
    trend = 0                            # +1 bullish, -1 bearish
    for t in range(1, len(candles)):
        change = legs[t] - legs[t - 1]
        idx = t - size
        if idx >= 0:
            if change == -1:
                cur_high = [candles[idx].high, idx, False]
            elif change == +1:
                cur_low = [candles[idx].low, idx, False]
        c = candles[t]
        p = candles[t - 1]
        if cur_high and not cur_high[2] and p.close <= cur_high[0] < c.close:   # crossover
            kind = 'CHOCH' if trend == BEARISH else 'BOS'
            cur_high[2] = True
            trend = BULLISH
            yield {'index': t, 'bias': 'BULLISH', 'kind': kind,
                   'level': cur_high[0], 'pivot_index': cur_high[1]}
        if cur_low and not cur_low[2] and p.close >= cur_low[0] > c.close:      # crossunder
            kind = 'CHOCH' if trend == BULLISH else 'BOS'
            cur_low[2] = True
            trend = BEARISH
            yield {'index': t, 'bias': 'BEARISH', 'kind': kind,
                   'level': cur_low[0], 'pivot_index': cur_low[1]}


def order_blocks(candles: list[Candle], size: int, max_blocks: int = 10) -> list[SMCOrderBlock]:
    """LuxAlgo storeOrdeBlock: on each structure break, the order block is the EXTREME parsed bar
    within the leg (from the broken pivot to the break bar) — max parsedHigh for a bearish OB, min
    parsedLow for a bullish OB. Uses parsed highs/lows so volatile wicks don't anchor the block."""
    pH, pL = parsed_highs_lows(candles)
    blocks: list[SMCOrderBlock] = []
    for brk in structure_breaks(candles, size):
        lo_i, hi_i = brk['pivot_index'], brk['index']
        if hi_i <= lo_i:
            continue
        if brk['bias'] == 'BULLISH':
            # bullish break -> bullish OB at the bar with the lowest parsedLow in the leg (demand)
            seg = range(lo_i, hi_i)
            j = min(seg, key=lambda k: pL[k])
            bias = 'BULLISH'
        else:
            seg = range(lo_i, hi_i)
            j = max(seg, key=lambda k: pH[k])
            bias = 'BEARISH'
        b = candles[j]
        # LuxAlgo mitigation (deleteOrderBlocks, HIGHLOW mode): a bullish OB is mitigated once a later
        # low trades below its low; a bearish OB once a later high trades above its high.
        mitigated = False
        for k in range(hi_i + 1, len(candles)):
            if bias == 'BULLISH' and candles[k].low < pL[j]:
                mitigated = True
                break
            if bias == 'BEARISH' and candles[k].high > pH[j]:
                mitigated = True
                break
        blocks.insert(0, SMCOrderBlock(high=pH[j], low=pL[j], time=b.at, bias=bias,
                                       block_type='SWING' if size >= 50 else 'INTERNAL', body_high=max(b.open, b.close),
                                       body_low=min(b.open, b.close), strength=0.0,
                                       mitigated=mitigated, touch_count=0))
        if len(blocks) > max_blocks:
            blocks.pop()
    return blocks


# --------------------------------------------------------------------------- incremental (stateful) form
# The functions above are BATCH detectors: they start with an empty state at candles[0] (leg = bearish, no
# pivot, no trend). That is right when they are run ONCE over a whole chart - and wrong when they are run on
# a sliding window each bar, because every call then starts blind at a different bar: a size-50 detector
# re-run on the last 150 candles invents pivots at the window's edge, "finds" breaks of them that the chart
# never drew, dates them in the past, and - since every call starts in a bearish leg - finds far more
# bearish than bullish ones (audit S-A2; ABB 2025-12-15).
#
# The classes below are the same detectors in INCREMENTAL form: the state Pine keeps in `var`s, advanced one
# closed candle at a time. Feeding candles c0..cN one by one leaves exactly the state the batch detectors
# report for [c0..cN] (tests/test_smc_structure_incremental.py asserts this bar by bar). State only - the
# last size+1 candles per size, never the history.
from collections import deque


class LegTracker:
    """leg / pivots / BOS-CHoCH / order blocks for ONE size, one closed candle at a time.

    Equivalent, bar for bar, to `pivots`, `structure_breaks` and `order_blocks` run on everything fed so
    far. `breaks` keeps the last `max_breaks` breaks (oldest first) as dicts
    {index, bias, kind, level, pivot_index, time, pivot_time}; `blocks` the last `max_blocks` order blocks,
    most recent first (as `order_blocks` returns them), with LuxAlgo mitigation kept up to date."""

    def __init__(self, size: int, max_breaks: int = 40, max_blocks: int = 10, block_type: str = 'SWING',
                 mitigate_on_break_bar: bool = False):
        self.size = size
        # LuxAlgo runs deleteOrderBlocks AFTER displayStructure on the same bar, so a block can die on the very
        # bar whose break created it (a break bar that also trades through the block's far edge). The batch
        # `order_blocks` (and this tracker by default, to stay equal to it) only checks later bars.
        self.mitigate_on_break_bar = mitigate_on_break_bar
        self.max_breaks, self.max_blocks = max_breaks, max_blocks
        self.block_type = block_type           # 'SWING' (size 50) / 'INTERNAL' (size 5): the blocks' label
        self.new_pivot = None                  # ('HIGH'|'LOW', level, pivot bar time) confirmed by the last candle
        self.win = deque(maxlen=size + 1)      # (candle, parsedHigh, parsedLow) of the last size+1 bars
        self.n = 0                             # candles consumed
        self.leg = BEARISH_LEG
        self.prev_close = None
        # current pivot high / low: [level, index, crossed, time, extreme (pL or pH), extreme-bar tuple]
        self.cur_high = None
        self.cur_low = None
        self.trend = 0                         # +1 bullish, -1 bearish, 0 none yet
        self.last_high: SMCPivot | None = None  # most recent confirmed pivot high / low (as `pivots`)
        self.last_low: SMCPivot | None = None
        self.breaks: list[dict] = []
        self.blocks: list[SMCOrderBlock] = []

    def copy(self) -> 'LegTracker':
        import copy as _copy
        o = LegTracker(self.size, self.max_breaks, self.max_blocks, self.block_type, self.mitigate_on_break_bar)
        o.new_pivot = self.new_pivot
        o.win = deque(self.win, maxlen=self.size + 1)
        o.n, o.leg, o.prev_close, o.trend = self.n, self.leg, self.prev_close, self.trend
        o.cur_high = list(self.cur_high) if self.cur_high else None
        o.cur_low = list(self.cur_low) if self.cur_low else None
        o.last_high = _copy.copy(self.last_high)
        o.last_low = _copy.copy(self.last_low)
        o.breaks = [dict(b) for b in self.breaks]
        o.blocks = [_copy.copy(b) for b in self.blocks]
        return o

    def update(self, candle: Candle, p_high: float, p_low: float, guard=None) -> list[dict]:
        """Consume one closed candle (with its parsed high/low). Returns the breaks made BY this candle.

        `guard(bias, level) -> bool`, when given, is LuxAlgo's `extraCondition` for the internal structure: a
        crossing it refuses is NOT a break at all - the pivot stays uncrossed, the trend is unchanged and no
        order block is stored (Pine: the whole `if ta.crossover(...) and not crossed and extraCondition` block
        is skipped)."""
        size, t = self.size, self.n
        self.new_pivot = None
        self.win.append((candle, p_high, p_low))
        # LuxAlgo mitigation (HIGH/LOW): a block dies when a bar AFTER its break trades through its far edge.
        for b in self.blocks:
            if not b.mitigated and ((b.bias == 'BULLISH' and candle.low < b.low) or
                                    (b.bias == 'BEARISH' and candle.high > b.high)):
                b.mitigated = True
        prev_leg = self.leg
        if t >= size:                                          # == len(self.win) == size + 1
            pivot_bar = self.win[0][0]
            it = iter(self.win); next(it)
            hi = lo = None
            for c, _, _ in it:                                 # the `size` bars after the pivot bar
                hi = c.high if hi is None or c.high > hi else hi
                lo = c.low if lo is None or c.low < lo else lo
            if pivot_bar.high > hi:
                self.leg = BEARISH_LEG
            elif pivot_bar.low < lo:
                self.leg = BULLISH_LEG
        made = []
        if t >= 1:
            change = self.leg - prev_leg
            if change:
                idx = t - size
                pb = self.win[0][0]
                # the order-block candidate so far: extreme parsed bar from the pivot bar up to the PREVIOUS bar
                prior = list(self.win)[:-1]
                if change == -1:
                    j = min(range(len(prior)), key=lambda k: prior[k][2])       # first lowest parsedLow
                    self.cur_high = [pb.high, idx, False, pb.at, prior[j][2], prior[j]]
                    self.last_high = SMCPivot(
                        level=pb.high, time=pb.at, bar_index=idx, pivot_type='HIGH',
                        is_strong=(self.last_high is None or pb.high > self.last_high.level))
                    self.new_pivot = ('HIGH', pb.high, pb.at)
                else:
                    j = max(range(len(prior)), key=lambda k: prior[k][1])       # first highest parsedHigh
                    self.cur_low = [pb.low, idx, False, pb.at, prior[j][1], prior[j]]
                    self.last_low = SMCPivot(
                        level=pb.low, time=pb.at, bar_index=idx, pivot_type='LOW',
                        is_strong=(self.last_low is None or pb.low < self.last_low.level))
                    self.new_pivot = ('LOW', pb.low, pb.at)
            pc, cc = self.prev_close, candle.close
            ch, cl = self.cur_high, self.cur_low
            if ch and not ch[2] and pc <= ch[0] < cc and (guard is None or guard('BULLISH', ch[0])):  # crossover
                kind = 'CHOCH' if self.trend == BEARISH else 'BOS'
                ch[2] = True
                self.trend = BULLISH
                made.append(self._record(t, candle, 'BULLISH', kind, ch))
            if cl and not cl[2] and pc >= cl[0] > cc and (guard is None or guard('BEARISH', cl[0])):  # crossunder
                kind = 'CHOCH' if self.trend == BULLISH else 'BOS'
                cl[2] = True
                self.trend = BEARISH
                made.append(self._record(t, candle, 'BEARISH', kind, cl))
            # fold this bar into the running order-block candidates (strict: the FIRST extreme bar wins)
            if ch and not ch[2] and p_low < ch[4]:
                ch[4], ch[5] = p_low, self.win[-1]
            if cl and not cl[2] and p_high > cl[4]:
                cl[4], cl[5] = p_high, self.win[-1]
        if made and self.mitigate_on_break_bar:
            for b in self.blocks[:len(made)]:
                if (b.bias == 'BULLISH' and candle.low < b.low) or (b.bias == 'BEARISH' and candle.high > b.high):
                    b.mitigated = True
        self.prev_close = candle.close
        self.n += 1
        return made

    def _record(self, t: int, candle: Candle, bias: str, kind: str, piv: list) -> dict:
        brk = {'index': t, 'bias': bias, 'kind': kind, 'level': piv[0], 'pivot_index': piv[1],
               'time': candle.at, 'pivot_time': piv[3]}
        self.breaks.append(brk)
        if len(self.breaks) > self.max_breaks:
            self.breaks.pop(0)
        b, p_high, p_low = piv[5]
        self.blocks.insert(0, SMCOrderBlock(high=p_high, low=p_low, time=b.at, bias=bias,
                                            block_type=self.block_type, body_high=max(b.open, b.close),
                                            body_low=min(b.open, b.close), strength=0.0,
                                            mitigated=False, touch_count=0))
        if len(self.blocks) > self.max_blocks:
            self.blocks.pop()
        return brk


class StructureState:
    """Everything the engine needs from the swing (50) and internal (5) structure of ONE symbol, kept as
    state and advanced per closed candle: volatility parsing (ta.atr(200) RMA), both LegTrackers, and
    LuxAlgo's internal-vs-swing guard.

    internal_guard   True (LuxAlgo): an internal crossing of a level that IS the current swing level is not a
                     break at all (Pine `extraCondition`): no label, no trend change, no internal order block.
                     Also (same switch) a block can be mitigated on the bar of the break that created it, as
                     Pine's deleteOrderBlocks runs after displayStructure on that bar.
                     False (the first incremental version): the internal tracker still records it, sets its
                     trend and stores its block; only the label is hidden (`shown` False).
    equal_size       LuxAlgo's equal highs / lows (length 3, threshold 0.1 x ta.atr(200) AT the confirming bar,
                     consecutive pivots of the same type); each pool is retired once a later candle trades
                     through it (`taken_at`). 0 = not tracked here.
    zone_size        The premium/discount dealing range (design doc: size-10 pivots, reset each session, LuxAlgo
                     trailing extension): at a session's first candle the range is that candle; every candle
                     extends it (top = max high, bottom = min low); a size-`zone_size` pivot high (low) whose bar
                     is in this session resets the top (bottom) to that pivot - LuxAlgo's trailing.top/bottom.
                     0 = not tracked here.
    pine_atr         True (LuxAlgo): ta.atr(200) exactly - an RMA seeded with the SMA of the first 200 true
                     ranges (the first bar's true range is its high-low) and `na` before that, so no bar is
                     parsed as high-volatility and no equal level forms in the first 199 bars. False: the RMA
                     seeded with the first true range (the previous approximation).
    Always kept: the swing trailing extremes (LuxAlgo `trailing.top/bottom`: reset to each swing pivot, then
    extended by every high / low) - where LuxAlgo draws its Strong/Weak High and Low."""

    def __init__(self, swing_size: int = 50, internal_size: int = 5, atr_period: int = 200,
                 internal_guard: bool = False, equal_size: int = 0, equal_threshold: float = 0.1,
                 zone_size: int = 0, pine_atr: bool = False):
        self.atr_period = atr_period
        self.pine_atr = pine_atr
        self._tr_seed: list = []    # pine_atr: the first `atr_period` true ranges (the SMA seed)
        self.top = self.bottom = None               # swing trailing extremes (LuxAlgo trailing.top/bottom)
        self.top_at = self.bottom_at = None
        self.swing = LegTracker(swing_size, block_type='SWING', mitigate_on_break_bar=internal_guard)
        self.internal = LegTracker(internal_size, block_type='INTERNAL', mitigate_on_break_bar=internal_guard)
        self.internal_guard = internal_guard
        self.count = 0
        self.first_at = None
        self.last_at = None
        self._atr = None            # RMA true range, as running_atr
        self._prev = None           # previous candle (for the true range)
        # equal highs / lows (liquidity)
        self.equal_threshold = equal_threshold
        self.equal = LegTracker(equal_size) if equal_size else None
        self._eq_last = {'HIGH': None, 'LOW': None}       # the previous size-3 pivot level of each type
        self.pools: list[dict] = []                       # {kind, level, at (2nd pivot bar), taken_at}
        # premium / discount dealing range
        self.zone = LegTracker(zone_size) if zone_size else None
        self.zone_day = None
        self.zone_top = self.zone_bottom = None
        self.zone_top_at = self.zone_bottom_at = None

    def copy(self) -> 'StructureState':
        o = StructureState.__new__(StructureState)
        o.atr_period = self.atr_period
        o.pine_atr, o._tr_seed = self.pine_atr, list(self._tr_seed)
        o.top, o.bottom, o.top_at, o.bottom_at = self.top, self.bottom, self.top_at, self.bottom_at
        o.swing, o.internal = self.swing.copy(), self.internal.copy()
        o.internal_guard = self.internal_guard
        o.count, o.first_at, o.last_at = self.count, self.first_at, self.last_at
        o._atr, o._prev = self._atr, self._prev
        o.equal_threshold = self.equal_threshold
        o.equal = self.equal.copy() if self.equal is not None else None
        o._eq_last = dict(self._eq_last)
        o.pools = [dict(p) for p in self.pools]
        o.zone = self.zone.copy() if self.zone is not None else None
        o.zone_day, o.zone_top, o.zone_bottom = self.zone_day, self.zone_top, self.zone_bottom
        o.zone_top_at, o.zone_bottom_at = self.zone_top_at, self.zone_bottom_at
        return o

    @property
    def atr200(self) -> float:
        """ta.atr(200) (RMA) as of the latest candle, over everything fed (0 before the second candle)."""
        return self._atr or 0.0

    def _internal_guard(self, bias: str, level: float) -> bool:
        sp = self.swing.cur_high if bias == 'BULLISH' else self.swing.cur_low
        return not (sp is not None and sp[0] == level)

    def _advance_atr(self, candle: Candle) -> float:
        p = self._prev
        if self.pine_atr:
            tr = (candle.high - candle.low if p is None else
                  max(candle.high - candle.low, abs(candle.high - p.close), abs(candle.low - p.close)))
            if self._atr is None:
                self._tr_seed.append(tr)
                if len(self._tr_seed) == self.atr_period:
                    self._atr = sum(self._tr_seed) / self.atr_period
                    self._tr_seed = []
            else:
                self._atr = (self._atr * (self.atr_period - 1) + tr) / self.atr_period
            return self._atr or 0.0
        if p is None:
            return 0.0
        tr = max(candle.high - candle.low, abs(candle.high - p.close), abs(candle.low - p.close))
        self._atr = tr if self._atr is None else (self._atr * (self.atr_period - 1) + tr) / self.atr_period
        return self._atr

    def update(self, candle: Candle) -> None:
        atr = self._advance_atr(candle)
        high_vol = (candle.high - candle.low) >= (2 * atr) if atr else False
        p_high = candle.low if high_vol else candle.high
        p_low = candle.high if high_vol else candle.low
        self.swing.update(candle, p_high, p_low)
        # swing trailing extremes: extended by every bar, reset to a new swing pivot (Pine order irrelevant:
        # the pivot bar's high exceeds every bar after it up to the confirming one)
        if self.top is not None and candle.high > self.top:
            self.top, self.top_at = candle.high, candle.at
        if self.bottom is not None and candle.low < self.bottom:
            self.bottom, self.bottom_at = candle.low, candle.at
        npv = self.swing.new_pivot
        if npv is not None:
            if npv[0] == 'HIGH':
                self.top, self.top_at = npv[1], npv[2]
            else:
                self.bottom, self.bottom_at = npv[1], npv[2]
        if self.internal_guard:
            for brk in self.internal.update(candle, p_high, p_low, guard=self._internal_guard):
                brk['shown'] = True
        else:
            for brk in self.internal.update(candle, p_high, p_low):
                sp = self.swing.last_high if brk['bias'] == 'BULLISH' else self.swing.last_low
                brk['shown'] = not (sp is not None and sp.level == brk['level'])
        if self.equal is not None:
            self._update_equal(candle, p_high, p_low, atr)
        if self.zone is not None:
            self._update_zone(candle, p_high, p_low)
        self._prev = candle
        if self.first_at is None:
            self.first_at = candle.at
        self.last_at = candle.at
        self.count += 1

    def _update_equal(self, candle: Candle, p_high: float, p_low: float, atr: float) -> None:
        # a pool dies when a candle after it trades through it (LuxAlgo stops drawing liquidity once taken)
        for pool in self.pools:
            if pool['taken_at'] is None and ((pool['kind'] == 'HIGH' and candle.high > pool['level']) or
                                             (pool['kind'] == 'LOW' and candle.low < pool['level'])):
                pool['taken_at'] = candle.at
        self.equal.update(candle, p_high, p_low)
        np_ = self.equal.new_pivot
        if np_ is not None:
            kind, lvl, at = np_
            prev = self._eq_last[kind]
            if prev is not None and atr and abs(prev - lvl) < self.equal_threshold * atr:
                level = (lvl + prev) / 2
                # the bars between the pivot bar and this confirming bar (this one included) may already have
                # traded through the level: the pool is born taken at the first of them
                taken = None
                for c, _, _ in list(self.equal.win)[1:]:
                    if (kind == 'HIGH' and c.high > level) or (kind == 'LOW' and c.low < level):
                        taken = c.at
                        break
                self.pools.append({'kind': kind, 'level': level, 'at': at, 'taken_at': taken})
            self._eq_last[kind] = lvl
        if len(self.pools) > 40:            # keep every live pool, drop the oldest taken ones
            taken = [p for p in self.pools if p['taken_at'] is not None]
            for p in taken[:len(self.pools) - 40]:
                self.pools.remove(p)

    def live_pools(self, kind: str, latest_at=None) -> list[float]:
        """Equal-high ('HIGH') / equal-low ('LOW') levels still resting: not traded through by any candle
        before `latest_at` (the latest candle is the possible sweep candle: it still sees the level)."""
        return [p['level'] for p in self.pools if p['kind'] == kind and
                (p['taken_at'] is None or (latest_at is not None and p['taken_at'] == latest_at))]

    def _update_zone(self, candle: Candle, p_high: float, p_low: float) -> None:
        self.zone.update(candle, p_high, p_low)
        d = candle.at.date()
        if d != self.zone_day:              # a new session: the range starts again from its first candle
            self.zone_day = d
            self.zone_top, self.zone_top_at = candle.high, candle.at
            self.zone_bottom, self.zone_bottom_at = candle.low, candle.at
        else:
            if candle.high > self.zone_top:
                self.zone_top, self.zone_top_at = candle.high, candle.at
            if candle.low < self.zone_bottom:
                self.zone_bottom, self.zone_bottom_at = candle.low, candle.at
        np_ = self.zone.new_pivot
        if np_ is not None and np_[2].date() == d:
            kind, lvl, at = np_
            if kind == 'HIGH':
                self.zone_top, self.zone_top_at = lvl, at
            else:
                self.zone_bottom, self.zone_bottom_at = lvl, at

    @property
    def trend(self) -> str:
        """The swing trend as the engine names it: the bias of the last swing break (NEUTRAL before any)."""
        return {BULLISH: 'BULLISH', BEARISH: 'BEARISH'}.get(self.swing.trend, 'NEUTRAL')

    def shown_breaks(self) -> list[dict]:
        """Swing breaks and the internal breaks LuxAlgo would draw, oldest first; each carries `internal`.
        On the same candle the swing break sorts last (it is the more significant event)."""
        out = [dict(b, internal=False) for b in self.swing.breaks]
        out += [dict(b, internal=True) for b in self.internal.breaks if b.get('shown', True)]
        out.sort(key=lambda b: (b['time'], not b['internal']))
        return out


def retire_traded_through(levels, candles: list[Candle], kind: str) -> list:
    """Drop equal highs/lows (as `equal_highs_lows` returns them: (time, level)) that price has since
    TRADED THROUGH. An equal-high pool is resting liquidity only while no later bar has taken it out.

    The LATEST candle is not counted: the candle that takes a pool out is the sweep candle, and the sweep
    rule reads that very candle against the level (wick through, close back). The level is retired from
    the next candle on."""
    if not levels or len(candles) < 2:
        return list(levels)
    body = candles[:-1]
    out = []
    for at, lvl in levels:
        if kind == 'HIGH':
            gone = any(c.at > at and c.high > lvl for c in body)
        else:
            gone = any(c.at > at and c.low < lvl for c in body)
        if not gone:
            out.append((at, lvl))
    return out
