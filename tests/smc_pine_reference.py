"""An independent, literal transliteration of the LuxAlgo "Smart Money Concepts" Pine v5 bar loop - the TEST
reference for radar.smc_luxalgo.StructureState (it shares no code with it).

Per bar, in Pine's order: parsed high/low (ta.atr(200) volatility filter), getCurrentStructure(50) (swing
pivots + trailing extremes), getCurrentStructure(5, internal), getCurrentStructure(3, equal highs/lows),
displayStructure(internal) with extraCondition, displayStructure(swing), deleteOrderBlocks (High/Low source).
ta.atr(200) = ta.rma(ta.tr(true), 200): `na` for the first 199 bars, then the SMA of the first 200 true ranges
(the first bar's true range is high-low), then the RMA. While it is `na` no bar is high-volatility and no
equal level forms (a comparison with `na` is false).
"""
from __future__ import annotations


class _Pivot:
    def __init__(self):
        self.current = None      # currentLevel
        self.crossed = False
        self.bar = None          # barIndex
        self.time = None


def pine_smc(candles, swing_size=50, internal_size=5, eq_size=3, eq_threshold=0.1, atr_period=200):
    n = len(candles)
    H = [c.high for c in candles]
    L = [c.low for c in candles]
    C = [c.close for c in candles]
    pH, pL = [], []
    atr = None
    legs = {swing_size: 0, internal_size: 0, eq_size: 0}
    swingH, swingL, intH, intL, eqH, eqL = (_Pivot() for _ in range(6))
    swing_trend = internal_trend = 0
    out = {'swing_breaks': [], 'internal_breaks': [], 'swing_blocks': [], 'internal_blocks': [], 'eq': [],
           'pivots': [], 'trend_by_bar': [], 'trailing_by_bar': []}
    top = bottom = None

    def leg(size, t):
        if t < size:
            return legs[size]
        hi = max(H[t - size + 1:t + 1])
        lo = min(L[t - size + 1:t + 1])
        if H[t - size] > hi:
            legs[size] = 0
        elif L[t - size] < lo:
            legs[size] = 1
        return legs[size]

    def store_block(piv, bias, t, internal):
        seg = range(piv.bar, t)
        j = (max(seg, key=lambda k: (pH[k], -k)) if bias == 'BEARISH'
             else min(seg, key=lambda k: (pL[k], k)))
        blk = {'time': candles[j].at, 'high': pH[j], 'low': pL[j], 'bias': bias, 'alive': True,
               'made_at': candles[t].at}
        (out['internal_blocks'] if internal else out['swing_blocks']).append(blk)

    trs = []
    for t in range(n):
        tr = H[t] - L[t] if t == 0 else max(H[t] - L[t], abs(H[t] - C[t - 1]), abs(L[t] - C[t - 1]))
        trs.append(tr)
        if t == atr_period - 1:
            atr = sum(trs) / atr_period
        elif t >= atr_period:
            atr = (atr * (atr_period - 1) + tr) / atr_period
        a = atr or 0.0
        vol = (H[t] - L[t]) >= 2 * a if a else False
        pH.append(L[t] if vol else H[t])
        pL.append(H[t] if vol else L[t])
        # updateTrailingExtremes: trailing.top := math.max(high, trailing.top) (na until the first swing pivot)
        if top is not None:
            top = max(top, H[t])
        if bottom is not None:
            bottom = min(bottom, L[t])
        # getCurrentStructure for each size (swing, internal, equal)
        for size, ph, pl, kind in ((swing_size, swingH, swingL, 'swing'), (internal_size, intH, intL, 'internal'),
                                   (eq_size, eqH, eqL, 'eq')):
            before = legs[size]
            now = leg(size, t)
            if t == 0 or now == before:
                continue
            idx = t - size
            if now == 1:                                  # start of a bullish leg: pivot LOW at idx
                if kind == 'eq' and pl.current is not None and abs(pl.current - L[idx]) < eq_threshold * a:
                    out['eq'].append(('LOW', (pl.current + L[idx]) / 2, candles[idx].at))
                pl.current, pl.crossed, pl.bar, pl.time = L[idx], False, idx, candles[idx].at
                if kind == 'swing':
                    out['pivots'].append(('LOW', L[idx], candles[idx].at, t))
                    bottom = L[idx]                       # trailing.bottom := low[size]
            else:                                         # start of a bearish leg: pivot HIGH at idx
                if kind == 'eq' and ph.current is not None and abs(ph.current - H[idx]) < eq_threshold * a:
                    out['eq'].append(('HIGH', (ph.current + H[idx]) / 2, candles[idx].at))
                ph.current, ph.crossed, ph.bar, ph.time = H[idx], False, idx, candles[idx].at
                if kind == 'swing':
                    out['pivots'].append(('HIGH', H[idx], candles[idx].at, t))
                    top = H[idx]                          # trailing.top := high[size]
        # displayStructure(internal) then displayStructure(swing)
        for internal in (True, False):
            ph, pl = (intH, intL) if internal else (swingH, swingL)
            trend = internal_trend if internal else swing_trend
            if t > 0 and ph.current is not None and not ph.crossed and C[t] > ph.current >= C[t - 1]:
                extra = (not internal) or (intH.current != swingH.current)
                if extra:
                    tag = 'CHOCH' if trend == -1 else 'BOS'
                    ph.crossed = True
                    trend = 1
                    (out['internal_breaks'] if internal else out['swing_breaks']).append(
                        (candles[t].at, 'BULLISH', tag, ph.current))
                    store_block(ph, 'BULLISH', t, internal)
            if t > 0 and pl.current is not None and not pl.crossed and C[t] < pl.current <= C[t - 1]:
                extra = (not internal) or (intL.current != swingL.current)
                if extra:
                    tag = 'CHOCH' if trend == 1 else 'BOS'
                    pl.crossed = True
                    trend = -1
                    (out['internal_breaks'] if internal else out['swing_breaks']).append(
                        (candles[t].at, 'BEARISH', tag, pl.current))
                    store_block(pl, 'BEARISH', t, internal)
            if internal:
                internal_trend = trend
            else:
                swing_trend = trend
        # deleteOrderBlocks (High/Low mitigation source)
        for blk in out['internal_blocks'] + out['swing_blocks']:
            if blk['alive'] and ((blk['bias'] == 'BEARISH' and H[t] > blk['high']) or
                                 (blk['bias'] == 'BULLISH' and L[t] < blk['low'])):
                blk['alive'] = False
                blk['died_at'] = candles[t].at
        out['trend_by_bar'].append(swing_trend)
        out['trailing_by_bar'].append((top, bottom))
    return out
