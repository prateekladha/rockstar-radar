"""Pure, stdlib-only technical indicators for the SMC/ORB confluence layer.

Every function here is a pure function of its inputs (no I/O, no engine state) so it is trivially
unit-testable and reusable by both the live engine and backtests. No pandas/numpy — the rest of the
codebase is hand-rolled on the stdlib and we keep it that way.

Currently:
  - rsi()         : Wilder's RSI (the TradingView "RSI 14 close" default).
  - fib_pivots()  : Fibonacci pivot points (P, R1-R3, S1-S3) from a prior period's H/L/C.
  - nearest_level(): closest level to a price from a set, with side/distance helpers.
"""
from __future__ import annotations

from typing import Optional


# --------------------------------------------------------------------------------------------------
# RSI (Wilder)
# --------------------------------------------------------------------------------------------------
def rsi(closes: list[float], period: int = 14) -> Optional[float]:
    """Latest Wilder's RSI over `closes`, or None if there isn't enough data.

    Matches TradingView's default RSI (Wilder smoothing / RMA), which is what the trader reads as
    "RSI 14 close". Needs at least `period + 1` closes. Returns a value in [0, 100].

    Edge cases: an all-up series (no losses) -> 100; an all-down series (no gains) -> 0.
    """
    if period < 1 or closes is None or len(closes) < period + 1:
        return None

    # Seed: simple average of the first `period` gains/losses.
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period

    # Wilder smoothing across the remaining closes.
    for i in range(period + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period

    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0  # flat series -> neutral
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


# --------------------------------------------------------------------------------------------------
# EMA + EMA crossover (the EMA 5 / EMA 20 trend strategy)
# --------------------------------------------------------------------------------------------------
def ema_series(values: list[float], period: int) -> list[Optional[float]]:
    """Exponential moving average at each index, aligned to `values` (None until it's defined).

    SMA-seeded at index `period-1` (TradingView's EMA default), then the standard recursion with
    smoothing k = 2/(period+1). Positions before the seed are None so callers can align fast vs slow.
    """
    n = len(values) if values else 0
    out: list[Optional[float]] = [None] * n
    if period < 1 or n < period:
        return out
    k = 2.0 / (period + 1)
    prev = sum(values[:period]) / period     # SMA seed
    out[period - 1] = prev
    for i in range(period, n):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def ema(values: list[float], period: int) -> Optional[float]:
    """Latest EMA over `values`, or None if there isn't enough data (< `period` points)."""
    s = ema_series(values, period)
    return s[-1] if s and s[-1] is not None else None


def ema_cross(values: list[float], fast: int = 5, slow: int = 20, offset: int = 0) -> dict:
    """EMA(fast)/EMA(slow) crossover trend over a price series. Default EMA 5 vs EMA 20.

    `values` is the chosen source series (close/open/hl2/… — the caller selects it). `offset` shifts
    the read point back by N bars (TradingView EMA offset; 0 = latest, clamped to >= 0).

    trend: 'BULLISH' when the fast EMA is above the slow (fast crossed UP and stays above),
    'BEARISH' when below, 'NEUTRAL' when equal, None when there isn't enough data for both.
    cross: the MOST RECENT crossover as {'direction': 'UP'|'DOWN', 'index', 'bars_ago'}, or None if
    the two EMAs have not crossed within the supplied series. Pure function of `values`.
    """
    offset = max(0, int(offset or 0))
    series = values[:len(values) - offset] if (offset and values) else values
    fs = ema_series(series, fast)
    ss = ema_series(series, slow)
    ef = fs[-1] if fs else None
    es = ss[-1] if ss else None
    base = {'ema_fast': round(ef, 2) if ef is not None else None,
            'ema_slow': round(es, 2) if es is not None else None,
            'fast_period': fast, 'slow_period': slow, 'offset': offset,
            'trend': None, 'cross': None}
    if ef is None or es is None:
        return base
    base['trend'] = 'BULLISH' if ef > es else ('BEARISH' if ef < es else 'NEUTRAL')
    # Walk the aligned series to find the last sign change of (fast - slow).
    prev_sign = None
    n = len(series)
    for i in range(n):
        if fs[i] is None or ss[i] is None:
            continue
        d = fs[i] - ss[i]
        sign = 1 if d > 0 else (-1 if d < 0 else 0)
        if sign == 0:
            continue
        if prev_sign is not None and sign != prev_sign:
            base['cross'] = {'direction': 'UP' if sign > 0 else 'DOWN',
                             'index': i, 'bars_ago': n - 1 - i}
        prev_sign = sign
    return base


# --------------------------------------------------------------------------------------------------
# ADX — Average Directional Index (Wilder). Trend STRENGTH (not direction).
# --------------------------------------------------------------------------------------------------
def _wilder_smooth(vals: list[float], period: int) -> list[float]:
    """Wilder's smoothing: seed = sum of the first `period`, then s = s - s/period + v."""
    if len(vals) < period:
        return []
    out = [sum(vals[:period])]
    for v in vals[period:]:
        out.append(out[-1] - out[-1] / period + v)
    return out


def adx(highs: list[float], lows: list[float], closes: list[float], period: int = 14):
    """Average Directional Index (Wilder). Returns {'adx','plus_di','minus_di'} or None if too short.

    ADX is 0-100 and measures TREND STRENGTH, not direction: < ~20-25 = weak/chop (where breakouts
    whipsaw and stops get hit), > ~25 = a real trend. +DI/-DI give the direction. Used as a regime
    filter — arm ORB/SMC entries only when a trend is actually present, stand down in chop."""
    n = len(closes)
    if n < 2 * period + 1 or len(highs) != n or len(lows) != n:
        return None
    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    atr_s = _wilder_smooth(trs, period)
    pdm_s = _wilder_smooth(plus_dm, period)
    mdm_s = _wilder_smooth(minus_dm, period)
    if not atr_s:
        return None
    dxs = []
    for a, pd, md in zip(atr_s, pdm_s, mdm_s):
        if a == 0:
            dxs.append(0.0)
            continue
        pdi, mdi = 100 * pd / a, 100 * md / a
        s = pdi + mdi
        dxs.append(100 * abs(pdi - mdi) / s if s else 0.0)
    if len(dxs) < period:
        return None
    adx_val = sum(dxs[:period]) / period
    for dx in dxs[period:]:
        adx_val = (adx_val * (period - 1) + dx) / period
    a = atr_s[-1]
    pdi = 100 * pdm_s[-1] / a if a else 0.0
    mdi = 100 * mdm_s[-1] / a if a else 0.0
    return {'adx': round(adx_val, 2), 'plus_di': round(pdi, 2), 'minus_di': round(mdi, 2)}


# --------------------------------------------------------------------------------------------------
# Fibonacci pivot points
# --------------------------------------------------------------------------------------------------
# TradingView "Pivots Fibonacci" multipliers for R1-R3 / S1-S3.
_FIB_MULTS = (0.382, 0.618, 1.0)


def fib_pivots(high: float, low: float, close: float) -> dict[str, float]:
    """Fibonacci pivot levels from a prior period's High/Low/Close.

    Returns {'P','R1','R2','R3','S1','S2','S3'}. P = (H+L+C)/3; Rn = P + mult_n*(H-L);
    Sn = P - mult_n*(H-L) with mults (0.382, 0.618, 1.0). This is the standard TradingView
    "Pivots Fibonacci" calculation (the trader's "Pivots Fibonacci Auto" uses prior-session H/L/C).

    Raises ValueError on invalid input (non-positive prices or high < low).
    """
    if high is None or low is None or close is None:
        raise ValueError('fib_pivots: high/low/close are required')
    if high <= 0 or low <= 0 or close <= 0:
        raise ValueError(f'fib_pivots: prices must be positive (h={high}, l={low}, c={close})')
    if high < low:
        raise ValueError(f'fib_pivots: high ({high}) < low ({low})')

    p = (high + low + close) / 3.0
    rng = high - low
    r1, r2, r3 = (p + m * rng for m in _FIB_MULTS)
    s1, s2, s3 = (p - m * rng for m in _FIB_MULTS)
    return {
        'P': round(p, 2),
        'R1': round(r1, 2), 'R2': round(r2, 2), 'R3': round(r3, 2),
        'S1': round(s1, 2), 'S2': round(s2, 2), 'S3': round(s3, 2),
    }


# --------------------------------------------------------------------------------------------------
# Level helpers (used by the exit engine's "nearest structural level" logic)
# --------------------------------------------------------------------------------------------------
def nearest_level(price: float, levels: list[float], *, above: Optional[bool] = None
                  ) -> Optional[float]:
    """Closest level to `price` from `levels`.

    `above=True` restricts to levels strictly above price (e.g. a LONG target / SHORT stop),
    `above=False` to levels strictly below, `above=None` considers both sides. Returns None if no
    candidate qualifies.
    """
    if not price or not levels:
        return None
    if above is True:
        cands = [x for x in levels if x is not None and x > price]
    elif above is False:
        cands = [x for x in levels if x is not None and x < price]
    else:
        cands = [x for x in levels if x is not None]
    if not cands:
        return None
    return min(cands, key=lambda x: abs(x - price))
