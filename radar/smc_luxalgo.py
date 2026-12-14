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
                                       block_type='SWING', body_high=max(b.open, b.close),
                                       body_low=min(b.open, b.close), strength=0.0,
                                       mitigated=mitigated, touch_count=0))
        if len(blocks) > max_blocks:
            blocks.pop()
    return blocks
