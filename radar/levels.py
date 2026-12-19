"""Level Engine — confluence-based trade pricing.

Turns many indicators into entry / stop / target / qty / score, by (1) computing a pool of candidate
price levels from every indicator, (2) clustering levels that agree (within an ATR-scaled band) into
*confluence zones* whose strength is the sum of member weights, and (3) reading the trade off the
zones: entry at the reaction zone, stop just beyond the nearest invalidating zone, target at the next
opposing zone.

This module is PURE and DETERMINISTIC — no I/O, no FYERS, no engine/class state. It does not change any
live behaviour on its own; a caller opts in via `enabled(config)` (flag `use_level_engine`: OFF when the
key is absent, config.json ships it ON). Weights start EQUAL (pure confluence count) with multiplicative context modifiers; the real
per-indicator weights are meant to be DERIVED from a backtest, overriding `config['level_weights']`.

Reuses existing models (radar/models.py) and mirrors the engine's net-R:R cost formula
(radar/engine.py `_breakout_levels`) so paper/live pricing stays consistent.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

from .models import Candle, SMCOrderBlock, SMCFairValueGap

SUPPORT = 'support'
RESISTANCE = 'resistance'
BOTH = 'both'

# Equal base weights to start (honest: no subjective weighting — confluence COUNT first; backtest
# assigns the real weights later via config['level_weights']).
DEFAULT_BASE_WEIGHTS = {
    'PIVOT': 1.0, 'OB': 1.0, 'FVG': 1.0, 'POC': 1.0, 'VAH': 1.0, 'VAL': 1.0,
    'EQH': 1.0, 'EQL': 1.0, 'EMA5': 1.0, 'EMA20': 1.0, 'OR': 1.0, 'MTF': 1.0,
}

# Score-term weights (config['level_score_weights'] overrides). Equal-ish, transparent.
DEFAULT_SCORE_WEIGHTS = {'entry': 1.0, 'target': 1.0, 'rr': 1.0, 'volume': 1.0, 'trend': 1.0}


@dataclass
class Level:
    price: float
    kind: str              # PIVOT/OB/FVG/POC/VAH/VAL/EQH/EQL/EMA5/EMA20/OR/MTF
    side: str              # SUPPORT / RESISTANCE / BOTH (intrinsic bias; geometry still decides use)
    weight: float          # base_weight * context modifiers
    meta: dict = field(default_factory=dict)


@dataclass
class ConfluenceZone:
    lo: float
    hi: float
    center: float          # weighted centre
    side: str
    strength: float        # Σ member weights
    members: list = field(default_factory=list)


@dataclass
class TradePlan:
    direction: str         # LONG / SHORT
    entry: float
    stop: float
    targets: list          # ordered; targets[0] is nearest
    qty: int
    rr: Optional[float]
    score: Optional[float]
    zones_used: dict = field(default_factory=dict)   # {'entry':z,'stop':z,'target':z}
    avg_add: Optional[dict] = None                    # pre-planned averaging level, if any
    # True when NO real level ahead cleared the minimum reward:risk and the target was therefore set AT
    # the minimum reward:risk (entry ± min_rr × (risk + cost)). Only possible with the legacy switch
    # `orb_no_level_no_trade` = false; by default no target is made up (see `price_trade`).
    target_synthetic: bool = False
    # The nearest real level ahead of the entry (whether or not it cleared the minimum) and its net R:R
    # against the FINAL stop - used for an honest reason text when no level qualifies (targets == []).
    nearest_target: Optional[float] = None
    nearest_rr: Optional[float] = None


# --------------------------------------------------------------------------- flag / config helpers
def enabled(config: dict) -> bool:
    return bool((config or {}).get('use_level_engine', False))


def _base_weight(kind: str, config: dict) -> float:
    w = dict(DEFAULT_BASE_WEIGHTS)
    w.update((config or {}).get('level_weights', {}) or {})
    return float(w.get(kind, 1.0))


# --------------------------------------------------------------------------- level producers
def fib_pivots(prev_high: float, prev_low: float, prev_close: float, config: dict = None) -> list[Level]:
    """Classic floor-trader pivots from the prior session's H/L/C."""
    if not (prev_high and prev_low and prev_close) or prev_high <= prev_low:
        return []
    cfg = config or {}
    pp = (prev_high + prev_low + prev_close) / 3.0
    rng = prev_high - prev_low
    pts = {
        'PP': (pp, BOTH),
        'R1': (2 * pp - prev_low, RESISTANCE), 'S1': (2 * pp - prev_high, SUPPORT),
        'R2': (pp + rng, RESISTANCE),          'S2': (pp - rng, SUPPORT),
        'R3': (prev_high + 2 * (pp - prev_low), RESISTANCE),
        'S3': (prev_low - 2 * (prev_high - pp), SUPPORT),
    }
    w = _base_weight('PIVOT', cfg)
    return [Level(price=p, kind='PIVOT', side=s, weight=w, meta={'name': name})
            for name, (p, s) in pts.items() if p > 0]


def _ema_series(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        return []
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period        # SMA seed
    out = [ema]
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
        out.append(ema)
    return out


def emas(candles: list[Candle], periods=(5, 20), config: dict = None) -> list[Level]:
    """EMA 5 / EMA 20 as dynamic levels. Slope-weighted: a flat EMA acts like a real level, a steep
    one is more a momentum guide, so its weight as a *level* is scaled down when sloping hard."""
    cfg = config or {}
    closes = [c.close for c in candles]
    out = []
    atr = _atr(candles)
    for p in periods:
        series = _ema_series(closes, p)
        if len(series) < 2:
            continue
        val, slope = series[-1], series[-1] - series[-2]
        kind = f'EMA{p}'
        # slope modifier: |slope| relative to ATR; steep -> weaker as a static level (down to 0.4x)
        steep = min(abs(slope) / atr, 1.0) if atr else 0.0
        mod = 1.0 - 0.6 * steep
        out.append(Level(price=val, kind=kind, side=BOTH,
                         weight=_base_weight(kind, cfg) * mod,
                         meta={'period': p, 'slope': slope, 'slope_mod': mod}))
    return out


def _profile(candles: list[Candle], bins: int, va_pct: float):
    """Volume-by-price histogram -> (POC, VAH, VAL). Each candle's volume is spread uniformly across
    the price bins its [low, high] range spans."""
    if not candles:
        return None
    lo = min(c.low for c in candles)
    hi = max(c.high for c in candles)
    if hi <= lo:
        return None
    width = (hi - lo) / bins
    vol = [0.0] * bins

    def idx(price):
        return min(bins - 1, max(0, int((price - lo) / width)))

    for c in candles:
        b0, b1 = idx(c.low), idx(c.high)
        span = b1 - b0 + 1
        share = c.volume / span
        for b in range(b0, b1 + 1):
            vol[b] += share

    total = sum(vol)
    if total <= 0:
        return None
    poc_bin = max(range(bins), key=lambda b: vol[b])
    # expand value area around POC until it covers va_pct of volume
    lo_b = hi_b = poc_bin
    acc = vol[poc_bin]
    target = va_pct * total
    while acc < target and (lo_b > 0 or hi_b < bins - 1):
        below = vol[lo_b - 1] if lo_b > 0 else -1
        above = vol[hi_b + 1] if hi_b < bins - 1 else -1
        if above >= below:
            hi_b += 1
            acc += vol[hi_b]
        else:
            lo_b -= 1
            acc += vol[lo_b]

    def center(b):
        return lo + (b + 0.5) * width

    return center(poc_bin), lo + (hi_b + 1) * width, lo + lo_b * width   # POC, VAH, VAL


def volume_profile(candles: list[Candle], config: dict = None, fixed_range: tuple = None) -> list[Level]:
    """Session volume profile (all candles) or a Fixed-Range profile (a (start,end) index slice)."""
    cfg = config or {}
    bins = int(cfg.get('vp_bins', 24))
    va = float(cfg.get('vp_value_area_pct', 0.70))
    src = candles
    tag = 'session'
    if fixed_range:
        a, b = fixed_range
        src = candles[a:b]
        tag = 'fixed_range'
    res = _profile(src, bins, va)
    if not res:
        return []
    poc, vah, val = res
    return [
        Level(price=poc, kind='POC', side=BOTH, weight=_base_weight('POC', cfg), meta={'vp': tag}),
        Level(price=vah, kind='VAH', side=RESISTANCE, weight=_base_weight('VAH', cfg), meta={'vp': tag}),
        Level(price=val, kind='VAL', side=SUPPORT, weight=_base_weight('VAL', cfg), meta={'vp': tag}),
    ]


def _swings(candles: list[Candle], w: int):
    """Local swing highs/lows over a +/- w window -> (highs[], lows[]) of prices."""
    highs, lows = [], []
    n = len(candles)
    for i in range(w, n - w):
        seg = candles[i - w:i + w + 1]
        if candles[i].high >= max(c.high for c in seg):
            highs.append(candles[i].high)
        if candles[i].low <= min(c.low for c in seg):
            lows.append(candles[i].low)
    return highs, lows


def eqh_eql(candles: list[Candle], config: dict = None) -> list[Level]:
    """Equal Highs / Equal Lows — liquidity pools (clusters of swing highs/lows within tol*ATR).
    EQH sits above as resistance/target liquidity; EQL below as support/target liquidity."""
    cfg = config or {}
    w = int(cfg.get('eq_swing_window', 2))
    tol = float(cfg.get('eq_tol_atr_frac', 0.15)) * _atr(candles)
    if tol <= 0 or len(candles) < 2 * w + 1:
        return []
    highs, lows = _swings(candles, w)
    out = []
    for prices, kind, side in ((highs, 'EQH', RESISTANCE), (lows, 'EQL', SUPPORT)):
        for price, n in _cluster_equal(prices, tol):
            if n >= 2:
                out.append(Level(price=price, kind=kind, side=side,
                                 weight=_base_weight(kind, cfg) * (1 + 0.25 * (n - 2)),
                                 meta={'touches': n}))
    return out


def _cluster_equal(prices: list[float], tol: float):
    """Group near-equal prices; yield (mean_price, count) per cluster with >1 member."""
    if not prices:
        return
    s = sorted(prices)
    group = [s[0]]
    for p in s[1:]:
        if p - group[-1] <= tol:
            group.append(p)
        else:
            if len(group) >= 2:
                yield sum(group) / len(group), len(group)
            group = [p]
    if len(group) >= 2:
        yield sum(group) / len(group), len(group)


def opening_range(or_high: float, or_low: float, config: dict = None) -> list[Level]:
    cfg = config or {}
    out = []
    if or_high:
        out.append(Level(price=or_high, kind='OR', side=RESISTANCE,
                         weight=_base_weight('OR', cfg), meta={'name': 'OR_high'}))
    if or_low:
        out.append(Level(price=or_low, kind='OR', side=SUPPORT,
                         weight=_base_weight('OR', cfg), meta={'name': 'OR_low'}))
    return out


def mtf_levels(prev: dict, config: dict = None) -> list[Level]:
    """Higher-timeframe reference levels, e.g.
    {'day_high':..,'day_low':..,'week_high':..,'week_low':..,'month_high':..,'month_low':..}."""
    cfg = config or {}
    w = _base_weight('MTF', cfg)
    out = []
    for name, price in (prev or {}).items():
        if not price:
            continue
        side = RESISTANCE if name.endswith('_high') else SUPPORT if name.endswith('_low') else BOTH
        out.append(Level(price=price, kind='MTF', side=side, weight=w, meta={'name': name}))
    return out


def mtf_from_instrument(info) -> dict:
    """Build the MTF level dict (prev day/week/month high-low) from an Instrument for `mtf_levels`."""
    out = {}
    for name, attr in (('day_high', 'previous_high'), ('day_low', 'previous_low'),
                       ('week_high', 'previous_week_high'), ('week_low', 'previous_week_low'),
                       ('month_high', 'previous_month_high'), ('month_low', 'previous_month_low')):
        v = getattr(info, attr, 0) or 0
        if v > 0:
            out[name] = v
    return out


def prior_session_levels(resistance: list[float], support: list[float], config: dict = None) -> list[Level]:
    """Adapter for the prior-session S/R the engines already track (Instrument.resistance/support —
    prior-20-session daily highs/lows). Fed as MTF reference levels."""
    cfg = config or {}
    w = _base_weight('MTF', cfg)
    out = [Level(price=r, kind='MTF', side=RESISTANCE, weight=w, meta={'src': 'prior_high'})
           for r in (resistance or []) if r > 0]
    out += [Level(price=s, kind='MTF', side=SUPPORT, weight=w, meta={'src': 'prior_low'})
            for s in (support or []) if s > 0]
    return out


def levels_from_order_blocks(obs: list[SMCOrderBlock], config: dict = None) -> list[Level]:
    """Adapter: reuse the SMC engine's order blocks. Bullish OB = demand (support), bearish = supply
    (resistance). Fresh/unmitigated blocks weigh more; mitigated ones less."""
    cfg = config or {}
    base = _base_weight('OB', cfg)
    out = []
    for ob in obs or []:
        price = ob.body_low if (ob.bias == 'BULLISH' and ob.body_low) else \
                ob.body_high if (ob.bias == 'BEARISH' and ob.body_high) else (ob.high + ob.low) / 2
        fresh = 1.5 if not ob.mitigated else 0.7
        side = SUPPORT if ob.bias == 'BULLISH' else RESISTANCE
        out.append(Level(price=price, kind='OB', side=side,
                         weight=base * fresh * (1 + 0.5 * (ob.strength or 0)),
                         meta={'bias': ob.bias, 'mitigated': ob.mitigated, 'block': ob.block_type}))
    return out


def levels_from_fvgs(fvgs: list[SMCFairValueGap], config: dict = None) -> list[Level]:
    """Adapter: reuse the SMC engine's fair value gaps. Unfilled gaps weigh more."""
    cfg = config or {}
    base = _base_weight('FVG', cfg)
    out = []
    for g in fvgs or []:
        if g.filled:
            continue
        side = SUPPORT if g.bias == 'BULLISH' else RESISTANCE
        out.append(Level(price=(g.high + g.low) / 2, kind='FVG', side=side,
                         weight=base * (1 - 0.5 * (g.fill_percentage or 0) / 100),
                         meta={'bias': g.bias, 'fill_pct': g.fill_percentage}))
    return out


# --------------------------------------------------------------------------- clustering & pricing
def _atr(candles: list[Candle], period: int = 14) -> float:
    if len(candles) < 2:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        c, p = candles[i], candles[i - 1]
        trs.append(max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close)))
    tail = trs[-period:] if len(trs) >= period else trs
    return sum(tail) / len(tail) if tail else 0.0


def build_zones(levels: list[Level], atr: float, config: dict = None) -> list[ConfluenceZone]:
    """Cluster levels within band_frac*ATR of one another into confluence zones.
    strength = Σ member weights; center = weight-weighted mean; side = net of members."""
    cfg = config or {}
    if not levels:
        return []
    band = float(cfg.get('zone_band_atr_frac', 0.20)) * atr
    if band <= 0:
        band = max(l.price for l in levels) * 0.001        # 0.1% fallback when ATR missing
    ordered = sorted(levels, key=lambda l: l.price)
    zones, group = [], [ordered[0]]
    for lv in ordered[1:]:
        if lv.price - group[-1].price <= band:
            group.append(lv)
        else:
            zones.append(_make_zone(group))
            group = [lv]
    zones.append(_make_zone(group))
    return zones


def _make_zone(members: list[Level]) -> ConfluenceZone:
    strength = sum(m.weight for m in members)
    wsum = strength or 1.0
    center = sum(m.price * m.weight for m in members) / wsum
    sup = sum(m.weight for m in members if m.side in (SUPPORT, BOTH))
    res = sum(m.weight for m in members if m.side in (RESISTANCE, BOTH))
    side = SUPPORT if sup > res else RESISTANCE if res > sup else BOTH
    return ConfluenceZone(lo=min(m.price for m in members), hi=max(m.price for m in members),
                          center=center, side=side, strength=strength, members=list(members))


def net_rr(entry: float, stop: float, target: float, side: str, cost_pct: float) -> Optional[float]:
    """Net reward:risk after round-trip cost — same formula as engine `_breakout_levels`."""
    cost = entry * (cost_pct or 0) / 100.0
    reward = ((target - entry) if side == 'LONG' else (entry - target)) - cost
    risk = abs(entry - stop) + cost
    return reward / risk if risk > 0 else None


def rr_meets(rr: Optional[float], min_rr: float) -> bool:
    """THE reward:risk gate: tradeable iff net R:R >= the minimum - a STRICT comparison, no tolerance (the
    engine's rule since the start; the owner has not approved any change to what is tradeable). Used by the
    Level Engine's target choice and by the ORB state machine. A ratio a hair under the minimum (a target
    built to meet it exactly, recomputed in floating point: IDFCFIRSTB 2026-11-27, 0.49999999999999406)
    fails it; its reason text prints the value floored (`RadarEngine._rr_below`), so it never reads "0.50 < 0.5"."""
    return rr is not None and rr >= float(min_rr)


def _no_level_no_trade(cfg: dict) -> bool:
    """Owner decision (2026-12-19): with no real level ahead that clears the minimum net reward:risk there is NO
    trade - the target is never made up. `orb_no_level_no_trade` = false restores the old synthetic target."""
    return bool(cfg.get('orb_no_level_no_trade', True))


def _stop_before_target(cfg: dict) -> bool:
    """Owner decision (2026-12-19): the far-side (sweep-aware) stop is applied BEFORE the target is chosen, so the
    target is picked against the stop actually used. `orb_stop_before_target` = false restores the old order
    (target chosen against the zone stop, stop widened afterwards in `build_trade_plan`)."""
    return bool(cfg.get('orb_stop_before_target', True))


def price_trade(direction: str, price: float, zones: list[ConfluenceZone], atr: float,
                config: dict = None, fixed_entry: bool = False,
                far_stop: Optional[float] = None) -> Optional[TradePlan]:
    """Price an intraday trade from confluence zones.

    Entry: with `fixed_entry` the entry IS `price` (the ORB retest: a LIMIT at the opening-range edge - the
    level the order rests at, never moved). Otherwise the entry sits at `price` snapped to a confluence level
    only when one is within `entry_snap_atr`×ATR.
    Stop: just beyond the nearest confluence level on the risk side (ATR-buffered, floored at
    `zone_min_stop_atr`×ATR / `orb_min_stop_pct`), else an ATR stop - always on the correct side of entry. When
    `far_stop` is given (the sweep-aware stop beyond the opposite OR boundary) the stop is widened to it HERE,
    before the target is chosen, so reward:risk is judged against the stop really used.
    Target: the nearest confluence level ahead that clears the net-R:R floor against that final stop; farther
    levels are tried in order. With NO such level the plan comes back with `targets == []` (no trade) and the
    nearest level's figures for the reason text - unless `orb_no_level_no_trade` is false, which restores the
    old SYNTHETIC target placed at the minimum reward:risk (`target_synthetic`).
    Returns None only when ATR is unknown or the direction is invalid."""
    cfg = config or {}
    if not atr or atr <= 0:
        return None
    cost_pct = float(cfg.get('estimated_roundtrip_cost_pct', 0.15))
    min_rr = float(cfg.get('min_net_reward_risk', 2.0))
    snap = float(cfg.get('entry_snap_atr', 0.5)) * atr
    stop_buf = float(cfg.get('zone_stop_atr_buffer', 0.25)) * atr
    stop_atr = float(cfg.get('zone_stop_atr_mult', 1.0)) * atr
    # Min stop distance: the larger of an ATR fraction and a % of price — so a confluence level right
    # next to entry can't produce a 0.2% hair-trigger stop (which noise/slippage kills + over-sizes).
    min_stop = max(float(cfg.get('zone_min_stop_atr', 0.5)) * atr,
                   price * float(cfg.get('orb_min_stop_pct', 0.4) or 0) / 100.0)
    cost = price * cost_pct / 100.0

    def _at(z):                                     # the zone the fixed entry sits in (for the score only)
        return z.lo <= price <= z.hi

    if direction == 'LONG':
        if fixed_entry:
            entry = price
            entry_z = max((z for z in zones if _at(z)), key=lambda z: z.strength, default=None)
        else:
            # Entry at CMP, snapped UP to the strongest support whose top is within `snap` just below price.
            near = [z for z in zones if z.hi <= price and (price - z.hi) <= snap]
            entry_z = max(near, key=lambda z: z.strength, default=None)
            entry = entry_z.hi if entry_z else price
        # Stop: nearest confluence level below the risk floor, ATR-buffered; else an ATR stop.
        below = [z for z in zones if z.hi < entry - min_stop]
        stop_z = max(below, key=lambda z: z.hi, default=None)
        stop = (stop_z.lo - stop_buf) if stop_z else (entry - stop_atr)
        if stop > entry - min_stop:                          # guarantee a meaningful stop below entry
            stop = entry - max(stop_atr, min_stop)
        if far_stop is not None and 0 < far_stop < stop:
            stop = far_stop                                  # sweep-aware stop, BEFORE the target is chosen
        risk = entry - stop
        # Target: nearest confluence above entry that clears the R:R floor (farther ones tried in order).
        aboves = sorted((z for z in zones if z.lo > entry + min_stop), key=lambda z: z.lo)
        target_z = next((z for z in aboves if rr_meets(net_rr(entry, stop, z.lo, 'LONG', cost_pct) or 0, min_rr)), None)
        nearest = aboves[0].lo if aboves else None
        target = target_z.lo if target_z else None
        if target is None and not _no_level_no_trade(cfg):
            target = entry + min_rr * (risk + cost) + cost   # legacy: a made-up target at the minimum R:R
    elif direction == 'SHORT':
        if fixed_entry:
            entry = price
            entry_z = max((z for z in zones if _at(z)), key=lambda z: z.strength, default=None)
        else:
            near = [z for z in zones if z.lo >= price and (z.lo - price) <= snap]
            entry_z = max(near, key=lambda z: z.strength, default=None)
            entry = entry_z.lo if entry_z else price
        above = [z for z in zones if z.lo > entry + min_stop]
        stop_z = min(above, key=lambda z: z.lo, default=None)
        stop = (stop_z.hi + stop_buf) if stop_z else (entry + stop_atr)
        if stop < entry + min_stop:
            stop = entry + max(stop_atr, min_stop)
        if far_stop is not None and far_stop > stop:
            stop = far_stop
        risk = stop - entry
        belows = sorted((z for z in zones if z.hi < entry - min_stop), key=lambda z: -z.hi)
        target_z = next((z for z in belows if rr_meets(net_rr(entry, stop, z.hi, 'SHORT', cost_pct) or 0, min_rr)), None)
        nearest = belows[0].hi if belows else None
        target = target_z.hi if target_z else None
        if target is None and not _no_level_no_trade(cfg):
            target = entry - min_rr * (risk + cost) - cost
    else:
        return None

    nearest_rr = net_rr(entry, stop, nearest, direction, cost_pct) if nearest is not None else None
    if target is None:
        # No real level ahead clears the minimum: no target, no trade. The caller reports why.
        return TradePlan(direction=direction, entry=entry, stop=stop, targets=[], qty=0, rr=None, score=None,
                         zones_used={'entry': entry_z, 'target': None}, nearest_target=nearest,
                         nearest_rr=nearest_rr)
    rr = net_rr(entry, stop, target, direction, cost_pct)
    # Plan sanity check (unchanged): a plan a float hair under the floor still EXISTS here (its target was
    # built to meet the floor); whether it is TRADEABLE is the caller's `rr_meets` gate.
    if rr is None or rr < min_rr - 1e-6 or target <= 0:
        return None
    # Averaging: the next confluence between entry and stop (a pre-planned add on a deeper pullback).
    avg = None
    if direction == 'LONG':
        adds = [z for z in zones if stop < z.hi < entry]
        if adds:
            z = max(adds, key=lambda z: z.hi); avg = {'price': z.hi, 'zone_strength': z.strength}
    else:
        adds = [z for z in zones if entry < z.lo < stop]
        if adds:
            z = min(adds, key=lambda z: z.lo); avg = {'price': z.lo, 'zone_strength': z.strength}
    return TradePlan(direction=direction, entry=entry, stop=stop, targets=[target], qty=0, rr=rr,
                     score=None, zones_used={'entry': entry_z, 'target': target_z}, avg_add=avg,
                     target_synthetic=target_z is None, nearest_target=nearest, nearest_rr=nearest_rr)


def score_trade(plan: TradePlan, volume_conviction: float = 0.0, trend_align: float = 0.0,
                config: dict = None) -> float:
    """Composite 0-100: entry/target confluence strength + net R:R + volume + trend.
    `volume_conviction` in [0,1]; `trend_align` in [-1,1] (price/EMA/VWAP agreement)."""
    cfg = config or {}
    w = dict(DEFAULT_SCORE_WEIGHTS)
    w.update(cfg.get('level_score_weights', {}) or {})

    def sat(x):                                   # diminishing returns on raw strength
        return 1 - 1 / (1 + max(x, 0))

    ez = plan.zones_used.get('entry')
    tz = plan.zones_used.get('target')
    comp = {
        'entry': sat(ez.strength if ez else 0),
        'target': sat(tz.strength if tz else 0),
        'rr': min((plan.rr or 0) / 3.0, 1.0),
        'volume': max(0.0, min(volume_conviction, 1.0)),
        'trend': (max(-1.0, min(trend_align, 1.0)) + 1) / 2.0,
    }
    tot = sum(w.values()) or 1.0
    return round(100.0 * sum(comp[k] * w[k] for k in comp) / tot, 1)


def size_position(entry: float, stop: float, capital: float, risk_pct: float,
                  confidence: float = 1.0, lot: int = 1) -> int:
    """Risk-based sizing: qty = (capital * risk% ) / per-share-risk, scaled by confidence [0,1]."""
    per_share = abs(entry - stop)
    if per_share <= 0 or capital <= 0 or risk_pct <= 0:
        return 0
    risk_amt = capital * risk_pct / 100.0 * max(0.0, min(confidence, 1.0))
    qty = int(risk_amt / per_share)
    return (qty // lot) * lot if lot > 1 else qty


# --------------------------------------------------------------------------- orchestration
def collect_levels(*, candles: list[Candle], prev_day: dict = None, or_high: float = None,
                   or_low: float = None, order_blocks=None, fvgs=None, mtf: dict = None,
                   extra_levels: list = None, config: dict = None) -> list[Level]:
    """Gather the full level pool from every producer. Each input is optional; missing inputs just
    contribute no levels. `extra_levels` lets a caller inject already-known Level objects (e.g. the
    prior-session support/resistance the engine already tracks)."""
    cfg = config or {}
    levels: list[Level] = []
    if prev_day:
        levels += fib_pivots(prev_day.get('high'), prev_day.get('low'), prev_day.get('close'), cfg)
    levels += emas(candles, config=cfg)
    levels += volume_profile(candles, config=cfg)
    levels += eqh_eql(candles, config=cfg)
    levels += opening_range(or_high, or_low, cfg)
    levels += mtf_levels(mtf, cfg)
    levels += levels_from_order_blocks(order_blocks, cfg)
    levels += levels_from_fvgs(fvgs, cfg)
    levels += list(extra_levels or [])
    return levels


def build_trade_plan(*, direction: str, price: float, candles: list[Candle], capital: float = 0.0,
                     risk_pct: float = 0.0, config: dict = None, volume_conviction: float = 0.0,
                     trend_align: float = 0.0, confidence: float = 1.0, fixed_entry: bool = False,
                     **level_inputs) -> Optional[TradePlan]:
    """End-to-end: collect levels -> cluster -> price the trade -> score -> size. Returns a fully priced
    TradePlan; a plan with `targets == []` when no real level ahead clears the minimum reward:risk (no trade);
    None when no plan can be made at all (ATR unknown). Pure; the caller gates on `enabled(config)`."""
    cfg = config or {}
    atr = _atr(candles)
    levels = collect_levels(candles=candles, config=cfg, **level_inputs)
    zones = build_zones(levels, atr, cfg)
    # Sweep-aware stop (orb_stop_beyond_liquidity; code default OFF when the key is absent, config.json ships it
    # ON): the stop goes BEYOND the opposite OR boundary - the liquidity shelf where the crowd's breakout stops
    # sit - so a sweep of the range that reverses doesn't take us out. Wider risk => lower R:R.
    far = None
    if bool(cfg.get('orb_stop_beyond_liquidity', False)):
        or_hi, or_lo = level_inputs.get('or_high'), level_inputs.get('or_low')
        buf = (cfg.get('orb_struct_buffer_pct', 0.10) or 0.10) / 200.0
        far = (or_lo * (1 - buf) if or_lo else None) if direction == 'LONG' else \
              (or_hi * (1 + buf) if or_hi else None)
    before = _stop_before_target(cfg)
    plan = price_trade(direction, price, zones, atr, cfg, fixed_entry=fixed_entry,
                       far_stop=far if before else None)
    if plan is None:
        return None
    if far is not None and not before:
        # LEGACY order (`orb_stop_before_target` = false): the target was chosen against the zone stop and is NOT
        # re-chosen against this wider stop; rr is recomputed.
        if (direction == 'LONG' and far < plan.stop) or (direction == 'SHORT' and far > plan.stop):
            plan.stop = far
        if plan.targets:
            plan.rr = net_rr(plan.entry, plan.stop, plan.targets[0], direction,
                             cfg.get('estimated_roundtrip_cost_pct', 0.15))
        if plan.nearest_target is not None:
            plan.nearest_rr = net_rr(plan.entry, plan.stop, plan.nearest_target, direction,
                                     cfg.get('estimated_roundtrip_cost_pct', 0.15))
    if not plan.targets:
        return plan                                  # no real level: no trade (nothing to score or size)
    plan.score = score_trade(plan, volume_conviction, trend_align, cfg)
    plan.qty = size_position(plan.entry, plan.stop, capital, risk_pct, confidence)
    return plan
