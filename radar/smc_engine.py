"""Smart Money Concepts (SMC) engine for identifying institutional trading opportunities.

Implements structure detection, order blocks, premium/discount zones based on SMC methodology.
Enhanced with institutional-grade OB and FVG detection.
"""
from __future__ import annotations
import copy
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Tuple, Dict
from . import levels as level_engine
from . import smc_luxalgo
from .utils import now_ist
from .models import (
    Candle, Instrument, Tick, SMCPivot, SMCOrderBlock, SMCFairValueGap, SMCZone,
    SMCStructure, SMCOpportunity, SMCSymbolState
)
from .smc_detection import (
    detect_order_block_enhanced,
    detect_fair_value_gaps,
    update_order_block_mitigation,
    update_fvg_fill_status
)


def calculate_atr(candles: list[Candle], period: int = 14) -> float:
    """Calculate Average True Range for volatility measurement"""
    if len(candles) < period:
        return 0.0

    true_ranges = []
    for i in range(1, min(len(candles), period + 1)):
        high = candles[-i].high
        low = candles[-i].low
        prev_close = candles[-i-1].close if i < len(candles) else candles[-i].close

        tr = max(
            high - low,
            abs(high - prev_close),
            abs(low - prev_close)
        )
        true_ranges.append(tr)

    return sum(true_ranges) / len(true_ranges) if true_ranges else 0.0


def detect_leg(candles: list[Candle], size: int = 5) -> int:
    """Detect current market leg (0 = bearish, 1 = bullish)"""
    if len(candles) < size + 1:
        return 0

    # Check if we have a new leg high (bearish leg)
    pivot_high = candles[-size-1].high
    recent_highs = [c.high for c in candles[-size:]]
    new_leg_high = pivot_high > max(recent_highs)

    # Check if we have a new leg low (bullish leg)
    pivot_low = candles[-size-1].low
    recent_lows = [c.low for c in candles[-size:]]
    new_leg_low = pivot_low < min(recent_lows)

    if new_leg_high:
        return 0  # Bearish leg
    elif new_leg_low:
        return 1  # Bullish leg

    return 0


def detect_pivot(candles: list[Candle], size: int = 5) -> tuple[Optional[SMCPivot], Optional[SMCPivot]]:
    """Detect swing high and low pivots by scanning recent candles.

    Returns the most recent confirmed pivot high and pivot low found in the lookback window.
    A pivot is confirmed when it has 'size' candles on both left and right that don't exceed/break it.
    """
    if len(candles) < size * 2 + 1:
        return None, None

    pivot_high = None
    pivot_low = None

    # Scan from most recent possible pivot position backwards, checking the ~50 most
    # recent candidate positions. NB: the end bound must be depth-relative to `size`;
    # a fixed cap of 50 made `range(size, 50)` empty for size>=50, so major (size=50)
    # swings were never detected.
    scan_end = min(len(candles) - size, size + 50)

    for i in range(size, scan_end):
        pivot_idx = -(i + 1)  # Negative index from end
        pivot_candle = candles[pivot_idx]

        # Get left and right context for this potential pivot
        left_start = pivot_idx - size
        left_end = pivot_idx
        right_start = pivot_idx + 1
        right_end = pivot_idx + size + 1
        # right_end == 0 makes candles[right_start:0] empty; slice to the end instead.
        right_ctx = candles[right_start:] if right_end == 0 else candles[right_start:right_end]

        # Check for pivot high (only if we haven't found one yet)
        if pivot_high is None:
            left_highs = [c.high for c in candles[left_start:left_end]]
            right_highs = [c.high for c in right_ctx]

            if left_highs and right_highs:
                if pivot_candle.high >= max(left_highs) and pivot_candle.high >= max(right_highs):
                    pivot_high = SMCPivot(
                        level=pivot_candle.high,
                        time=pivot_candle.at,
                        bar_index=len(candles) + pivot_idx,
                        pivot_type='HIGH'
                    )

        # Check for pivot low (only if we haven't found one yet)
        if pivot_low is None:
            left_lows = [c.low for c in candles[left_start:left_end]]
            right_lows = [c.low for c in right_ctx]

            if left_lows and right_lows:
                if pivot_candle.low <= min(left_lows) and pivot_candle.low <= min(right_lows):
                    pivot_low = SMCPivot(
                        level=pivot_candle.low,
                        time=pivot_candle.at,
                        bar_index=len(candles) + pivot_idx,
                        pivot_type='LOW'
                    )

        # If we found both, we can stop scanning
        if pivot_high and pivot_low:
            break

    return pivot_high, pivot_low


def detect_order_block(candles: list[Candle], pivot: SMCPivot, bias: str) -> Optional[SMCOrderBlock]:
    """DEPRECATED: Basic order block detection - replaced by detect_order_block_enhanced().

    This function is kept for backwards compatibility but is no longer used.
    Use detect_order_block_enhanced() from smc_detection.py instead.
    """
    if len(candles) < 3:
        return None

    # Find the candle that created the pivot
    pivot_idx = None
    for i, candle in enumerate(candles):
        if abs((candle.at - pivot.time).total_seconds()) < 300:  # Within 5 minutes
            pivot_idx = i
            break

    if pivot_idx is None or pivot_idx == 0:
        return None

    # Order block is typically the candle before the pivot
    ob_candle = candles[pivot_idx - 1]

    return SMCOrderBlock(
        high=ob_candle.high,
        low=ob_candle.low,
        time=ob_candle.at,
        bias=bias,
        block_type='SWING'
    )


def calculate_zones(trailing_high: float, trailing_low: float,
                    eq_band_pct: float = 0.05) -> list[SMCZone]:
    """Premium / Equilibrium / Discount zones — LuxAlgo split (Issue #6, 2026-12-02).

    LuxAlgo splits the dealing range at the **50% equilibrium midline**: anything above is premium,
    anything below is discount, with equilibrium only a thin band around the midline (LuxAlgo draws
    0.475–0.525, i.e. a 5% band). `eq_band_pct` is that band's total width as a fraction of the range
    (default 0.05 = ±2.5% around the midline). This replaces the old 25/50/25 split, which only called
    the outer 25% premium/discount and traded far fewer setups than the chart shows.
    """
    if trailing_high <= trailing_low:
        return []

    range_size = trailing_high - trailing_low
    midline = trailing_low + 0.5 * range_size
    eq_half = max(0.0, min(eq_band_pct, 0.9)) / 2.0 * range_size

    premium = SMCZone(zone_type='PREMIUM', high=trailing_high, low=midline + eq_half)
    equilibrium = SMCZone(zone_type='EQUILIBRIUM', high=midline + eq_half, low=midline - eq_half)
    discount = SMCZone(zone_type='DISCOUNT', high=midline - eq_half, low=trailing_low)

    return [premium, equilibrium, discount]


def get_current_zone(price: float, zones: list[SMCZone]) -> Optional[SMCZone]:
    """Determine which zone the current price is in"""
    for zone in zones:
        if zone.low <= price <= zone.high:
            return zone
    return None


def zone_range(state, price: Optional[float] = None) -> tuple[Optional[float], Optional[float]]:
    """The active premium/discount range — the current 'swing leg'.

    With the session dealing range on (`smc_zone_swing_size`, default 10, under `smc_incremental_structure`;
    audit S-A4) the range is the structure state's size-10 trailing range of THIS session (reset each
    session, LuxAlgo trailing extension), extended by the ticks since the latest candle and by `price`
    itself - so price can never sit "beyond the range" with no zone (a stock making a new high is at the top
    of PREMIUM, not off the radar). Ticks of a session whose first candle has not closed yet are that
    session's whole range so far. Otherwise (switch off / no structure state) the previous rule:

    LuxAlgo-style: premium/discount are measured against the dealing range defined by the latest
    **swing high and swing low** (the strong/weak structure), NOT the absolute trailing extremes —
    which can freeze on a stale multi-day wick and make our zones disagree with the trader's chart.
    Falls back to internal (faster) pivots, then to the trailing extremes, and guards against an
    inverted range (swing low above swing high after a cross).
    """
    zh = getattr(state, 'zone_hi', None)
    if zh is not None:
        hi, lo = zh, state.zone_lo
        lh, ll, lday = getattr(state, 'live_hi', None), getattr(state, 'live_lo', None), getattr(state, 'live_day', None)
        if lh is not None:
            if lday is not None and lday != getattr(state, 'zone_day', None):
                hi, lo = lh, ll                        # a new session's first ticks: its range so far
            else:
                hi, lo = max(hi, lh), min(lo, ll)
        if price:
            hi, lo = max(hi, price), min(lo, price)
        return hi, lo
    hi = lo = None
    if state.swing_high and state.swing_low:
        hi, lo = state.swing_high.level, state.swing_low.level
    if (hi is None or lo is None or hi <= lo) and state.internal_high and state.internal_low:
        hi, lo = state.internal_high.level, state.internal_low.level
    if hi is None or lo is None or hi <= lo:
        hi, lo = state.trailing_high, state.trailing_low
    return hi, lo


def latest_break(state) -> Optional[SMCStructure]:
    """THE latest structure break: latest by CANDLE TIME (a swing break wins a tie with an internal break on
    the same candle). With `smc_incremental_structure` on it is the one definition for the score, the note
    and the opportunity (`recent_structure`, which the order engine's structure gate reads), and
    `state.structures` is kept sorted the same way, so `structures[-1]` is this break too. With it off the
    previous definitions stand (score / note: `structures[-1]`; opportunity: latest by time)."""
    structs = getattr(state, 'structures', None)
    if not structs:
        return None
    return max(structs, key=lambda x: (x.time, not x.internal))


def incremental_structure_on(config: dict) -> bool:
    """`smc_incremental_structure` (default OFF until the owner signs it off): the swing/internal structure is
    kept as state seeded from the full history (item 5), equal highs/lows are retired once traded through
    (item 7), the score and note use `latest_break` (item 8) and zone-entry recency is on the candle clock
    (item 9). OFF = the previous behaviour exactly. Needs `smc_faithful_detectors` (the LuxAlgo detectors)."""
    return bool(config.get('smc_faithful_detectors', True)) and bool(config.get('smc_incremental_structure', False))


def luxalgo_ob_freshness_on(config: dict) -> bool:
    """`smc_luxalgo_ob_freshness` (default OFF until the owner signs it off): a fresh order block is LuxAlgo's
    rule only (item 6). OFF = the legacy `update_order_block_mitigation` pass still runs on every tick."""
    return bool(config.get('smc_faithful_detectors', True)) and bool(config.get('smc_luxalgo_ob_freshness', False))


def _fix_on(config: dict, key: str) -> bool:
    """An audit fix that lives in the incremental structure state (2026-12-19 SMC audit, second pass): ON by
    default, effective only with `smc_incremental_structure` on (OFF = the previous behaviour exactly)."""
    return incremental_structure_on(config) and bool(config.get(key, True))


def zone_swing_size(config: dict) -> int:
    """`smc_zone_swing_size` (default 10; 0 = the previous swing-leg range): pivot size of the session dealing
    range for premium/discount (design doc SMC_ORB_STRATEGY_DESIGN.md section 6; audit S-A4)."""
    if not incremental_structure_on(config):
        return 0
    try:
        return max(0, int(config.get('smc_zone_swing_size', 10) if config.get('smc_zone_swing_size') is not None else 10))
    except (TypeError, ValueError):
        return 10


def structure_state_kwargs(config: dict) -> dict:
    """How the engine's StructureState is built for `config` (see radar.smc_luxalgo.StructureState)."""
    return dict(internal_guard=_fix_on(config, 'smc_luxalgo_internal_guard'),
                pine_atr=_fix_on(config, 'smc_luxalgo_atr200'),
                equal_size=3 if _fix_on(config, 'smc_luxalgo_equal_levels') else 0,
                zone_size=zone_swing_size(config))


def key_levels(state):
    """The strong/weak high and low as LuxAlgo labels them: with `smc_luxalgo_strong_weak` the swing TRAILING
    extremes (trailing.top/bottom: the last swing pivot, extended by every later high/low) - Strong High while
    the swing trend is bearish, Weak High while bullish (the low mirrors it). Without it: the last swing pivots
    with their previous strong/weak flag. (The structure mechanics - target, sweep pool, structure stop - keep
    using the swing pivots `state.swing_high/low`.)"""
    kh, kl = getattr(state, 'key_high', None), getattr(state, 'key_low', None)
    if kh is not None or kl is not None:
        return kh, kl
    return state.swing_high, state.swing_low


def _score_break(state) -> Optional[SMCStructure]:
    """The break the score and the note read: `latest_break` when the state is flagged for it
    (`smc_incremental_structure`), else the previous definition - the last one listed."""
    if getattr(state, 'latest_break_by_time', False):
        return latest_break(state)
    return state.structures[-1]


def _break_dict(b) -> Optional[dict]:
    """A structure break in the shape the opportunity exports: {type, bias, level, time, internal}."""
    if b is None:
        return None
    if isinstance(b, dict):
        return {'type': b['kind'], 'bias': b['bias'], 'level': b['level'],
                'time': b['time'].isoformat(), 'internal': bool(b.get('internal'))}
    return {'type': b.structure_type, 'bias': b.bias, 'level': b.level,
            'time': b.time.isoformat(), 'internal': bool(b.internal)}


def structure_gate_data(state, side: Optional[str], break_from: str = '09:30', cancel_by: str = 'swing') -> dict:
    """Structure data for the "break in my direction, then the pullback entry" rule - DATA ONLY, no gate.

      swing_break          the latest SWING (size-50) break
      internal_break       the latest INTERNAL (size-5) break LuxAlgo would draw
      aligned_break_today  the most recent break TODAY, from a candle at or after `break_from`, in the
                           trade's direction (bullish for a LONG, bearish for a SHORT), that has NOT been
                           followed by an opposite SWING break. A later internal counter-break does not
                           cancel it. None when there is no trade side or no such break.
                           cancel_by='any' (what the engine passes with smc_incremental_structure on): the
                           owner's rule - ANY later opposite break (swing or internal) cancels it; this is
                           exactly what the order engine's gate (`structure_break` = the latest break) enforces,
                           so the radar's "aligned break today" is the break the gate accepts.
    "Today" is the date of the latest candle the engine holds (candle clock, so replays agree with live).
    Each value is {type, bias, level, time, internal} or None."""
    tracker = getattr(state, 'structure', None)
    if tracker is not None:
        breaks = tracker.shown_breaks()
    else:           # legacy detectors / hand-built state: whatever the state lists
        breaks = [{'kind': x.structure_type, 'bias': x.bias, 'level': x.level, 'time': x.time,
                   'internal': bool(x.internal)}
                  for x in sorted(getattr(state, 'structures', None) or [], key=lambda x: (x.time, not x.internal))]
    swing = [b for b in breaks if not b['internal']]
    internal = [b for b in breaks if b['internal']]
    aligned = None
    want = 'BULLISH' if side == 'LONG' else 'BEARISH' if side == 'SHORT' else None
    candles = getattr(state, 'candles', None)
    if want and candles:
        today = candles[-1].at.date()
        for b in reversed(breaks):
            if b['bias'] != want or b['time'].date() != today or b['time'].strftime('%H:%M') < break_from:
                continue
            if any(x['bias'] != want and x['time'] > b['time'] for x in (breaks if cancel_by == 'any' else swing)):
                continue        # an opposite (SWING) break came after it: structure turned against the trade
            aligned = b
            break
    return {'swing_break': _break_dict(swing[-1] if swing else None),
            'internal_break': _break_dict(internal[-1] if internal else None),
            'aligned_break_today': _break_dict(aligned)}


def opportunity_structure_fields(opp) -> dict:
    """The structure fields every opportunity export carries (dashboard, simulation, snapshot): the latest
    break of any kind (`structure_break`, what the order engine's gate reads today) plus the swing /
    internal / aligned-today breaks of `structure_gate_data`."""
    rs = getattr(opp, 'recent_structure', None)
    return {'structure_break': _break_dict(rs),
            'swing_break': getattr(opp, 'swing_break', None),
            'internal_break': getattr(opp, 'internal_break', None),
            'aligned_break_today': getattr(opp, 'aligned_break_today', None)}


def _structural_stop(state, side: str, price: float, ob, sweep_wick, buf: float, atr: float,
                     atr_stop_dist: float, stop_mode: str, floor_dist: float, beyond_liquidity: bool):
    """The SMC stop as the setup defines it (`smc_structural_pricing`, audit S-A6/S-A7).

      1. The invalidation of the trigger: the tapped order block's far edge; for a liquidity sweep without
         a block, the sweep candle's wick; else (no trigger: legacy plans only) the swing with
         `smc_stop_mode` 'structure', else a flat ATR distance. A small cushion (`buf`) beyond it.
      2. Liquidity (`smc_stop_beyond_liquidity`): an equal-level / swing pool lying AT or just BEYOND that
         level - within one 5-minute ATR of the stop - is where the crowd's stops sit, so a sweep of it would
         take ours too: the stop goes beyond the farthest such pool. Pools between the entry and the level
         are irrelevant (sweeping them does not reach the stop) and distant pools are not ours to defend -
         the previous rule took the FARTHEST pool anywhere, which set stops at arbitrary distances.
      3. The daily-ATR floor (`smc_atr_stop_floor`) is a FLOOR only: it widens a stop that is nearer than it.
    Returns (stop, stop_source, stop_basis, stop_level): stop_source names what finally set the stop."""
    d = 1 if side == 'LONG' else -1
    if ob is not None:
        level, basis = (ob.low if d == 1 else ob.high), 'order_block'
    elif sweep_wick is not None:
        level, basis = sweep_wick, 'sweep'
    else:
        sw = state.swing_low if d == 1 else state.swing_high
        if stop_mode == 'structure' and sw is not None and (sw.level - price) * d < 0:
            level, basis = sw.level, 'structure'
        else:
            level, basis = None, 'atr'
    if level is None:
        stop, source = price - d * atr_stop_dist, 'atr'
    else:
        stop, source = level - d * buf, basis
        if beyond_liquidity:
            band = atr if atr > 0 else buf
            pools = list((state.equal_lows if d == 1 else state.equal_highs) or [])
            sw = state.swing_low if d == 1 else state.swing_high
            if sw is not None:
                pools.append(sw.level)
            near = [l for l in pools if (level - l) * d >= 0 and (level - l) * d <= band and (price - l) * d > 0]
            if near:
                far = min(near) if d == 1 else max(near)
                cand = far - d * buf
                if (stop - cand) * d > 0:
                    stop, source = cand, 'liquidity'
    if floor_dist > 0 and (price - stop) * d < floor_dist:
        stop, source = price - d * floor_dist, 'atr_floor'
    return stop, source, basis, level


def _plan_target(state, side: str, price: float):
    """Target: the nearest resting liquidity in the trade's direction (an equal-high/low pool still untaken,
    or the swing high/low), else the extreme of the candles the engine holds. (`state.trailing_high/low` only
    ever widen while the process runs and are re-cut from the buffer at a restart, so the old fallback
    differed between a restarted and a continuous engine - audit S-B1.)"""
    cs = getattr(state, 'candles', None) or []
    if side == 'LONG':
        tc = [l for l in (getattr(state, 'equal_highs', None) or []) if l > price]
        if state.swing_high and state.swing_high.level > price:
            tc.append(state.swing_high.level)
        return min(tc) if tc else (max(c.high for c in cs) if cs else state.trailing_high)
    tc = [l for l in (getattr(state, 'equal_lows', None) or []) if l < price]
    if state.swing_low and state.swing_low.level < price:
        tc.append(state.swing_low.level)
    return max(tc) if tc else (min(c.low for c in cs) if cs else state.trailing_low)


def _in_session(at) -> bool:
    """A bar of the regular session (09:15 <= start < 15:30). The live feed also builds 09:05/09:10 bars from
    pre-open ticks; the 5-year rule D test used the official 09:15+ candles only, so rule D ignores them."""
    m = at.hour * 60 + at.minute
    return 9 * 60 + 15 <= m < 15 * 60 + 30


def _today_session(candles) -> list:
    """Today's (the last candle's date) in-session completed bars, in order."""
    if not candles:
        return []
    day = candles[-1].at.date()
    return [c for c in candles if c.at.date() == day and _in_session(c.at)]


def ob_visits(candles, ob) -> int:
    """Rule D: how many separate times the completed in-session candles after the order block's own candle
    have traded into it (a run of touching candles is one visit). 0 or 1 = the first return; the forming bar
    is not counted (the candles list holds completed bars only)."""
    inz = [c.low <= ob.high and c.high >= ob.low for c in candles if c.at > ob.time and _in_session(c.at)]
    return sum(1 for k, v in enumerate(inz) if v and (k == 0 or not inz[k - 1]))


def vwap_side_pct(candles, side: str) -> Optional[float]:
    """Rule D: the last completed in-session candle's close against today's VWAP (typical price x volume of
    today's in-session completed candles), in %, signed so + means on the trade's side (long above, short
    below). None when today has no in-session candle or no volume yet."""
    today = _today_session(candles)
    num = vol = 0.0
    for c in today:
        v = float(c.volume or 0)
        num += (c.high + c.low + c.close) / 3.0 * v
        vol += v
    if vol <= 0:
        return None
    s = 1.0 if side == 'LONG' else -1.0
    return (today[-1].close / (num / vol) - 1.0) * s * 100.0


def today_bars_whole(candles) -> bool:
    """Rule D facts are only trusted when today's in-session bars run unbroken from 09:15 to the last one, at
    the candles' own width (5 minutes live; 1 minute when a user or a simulation runs 1-minute candles).
    After a mid-session restart or a late first start the list holds the restored opening bar and the bars
    since the restart (with a partly-seen bar at the seam) until the catch-up re-pulls the day, so VWAP and
    order-block visits would be counted from a day with holes."""
    at = [c.at for c in _today_session(candles)]
    if not at or (at[0].hour, at[0].minute) != (9, 15):
        return False
    steps = [(b - a).total_seconds() for a, b in zip(at, at[1:])]
    if not steps:
        return True
    width = min(steps)
    return width in (60.0, 300.0) and all(x == width for x in steps)


def rule_d_why(plan: dict, side: str) -> Optional[str]:
    """Rule D: take an SMC trade only when the stock is on the trade's side of today's VWAP (long above,
    short below) AND the order block has had at most one earlier visit (the tested rule). A plan without the
    facts (no order block, no VWAP, or today's bars incomplete) is skipped: the rule only passed with both.
    Returns the reason to skip, or None."""
    vw, touches = (plan or {}).get('vwap_pct'), (plan or {}).get('ob_touches')
    try:
        vw = None if vw is None else float(vw)
        touches = None if touches is None else int(touches)
    except (TypeError, ValueError):
        vw = touches = None
    if vw is None:
        return "Rule D: today's VWAP is not known yet (or today's candles are incomplete)."
    if vw <= 0:
        return ('Rule D: the stock is ' + ('below' if side == 'LONG' else 'above')
                + " today's VWAP, against this trade.")
    if touches is None:
        return 'Rule D: price is not in an order block (this is not an order-block entry).'
    if touches > 1:   # at most one earlier visit by a completed candle
        return f'Rule D: price has already been back to this order block {touches} times; the zone is used up.'
    return None


def derive_smc_trade_plan(state, zone, current_price: float, config: dict) -> Optional[dict]:
    """Derive a long/short auto-trade plan for an SMC opportunity, or None if untradeable.

    Product rules:
      - DISCOUNT zone -> LONG off a fresh BULLISH order block; PREMIUM zone -> SHORT off a fresh
        BEARISH order block. EQUILIBRIUM is never traded.
      - Entry is score-/zone-driven (the order engine applies the score>=threshold gate). The stop
        anchors to a fresh (unmitigated) order block of the matching bias when price sits inside one
        (tighter, structure-based); otherwise it falls back to a configurable ATR multiple from
        entry. Target = the next strong swing, else the opposite range extreme.
      - Reports net reward:risk (after round-trip costs). The order engine still enforces the 2:1
        gate, so a thin-R:R plan is reported (rr) but won't actually be traded.
      - `in_fresh_ob` is surfaced for the UI/telemetry; it is no longer required to produce a trade.
    """
    if zone is None or not current_price or current_price <= 0:
        return None
    zt = zone.zone_type
    if zt == 'DISCOUNT':
        side, want_bias = 'LONG', 'BULLISH'
    elif zt == 'PREMIUM':
        side, want_bias = 'SHORT', 'BEARISH'
    else:
        return None  # equilibrium — no trade

    # Most-recent fresh order block of the right bias that currently contains price.
    ob = None
    for cand in reversed(state.order_blocks or []):
        if cand.bias == want_bias and not cand.mitigated and cand.low <= current_price <= cand.high:
            ob = cand
            break
    in_fresh_ob = ob is not None

    # Sweep ENTRY trigger (config smc_sweep_entry, default OFF): a liquidity GRAB + reclaim on the latest
    # candle is a valid SMC entry EVENT even without an OB tap — price wicks BEYOND a liquidity pool
    # (equal-lows / swing-low for a long; equal-highs / swing-high for a short) then CLOSES back across it,
    # trapping the swept side. Pairs with smc_stop_beyond_liquidity (the stop then sits past the swept level).
    in_sweep = False
    sweep_wick = None          # the sweep candle's extreme beyond the swept level (its invalidation)
    if bool(config.get('smc_sweep_entry', False)):
        cs = getattr(state, 'candles', None) or []
        if cs:
            c = cs[-1]
            if side == 'LONG':
                pool = [l for l in (getattr(state, 'equal_lows', None) or []) if l < current_price]
                if state.swing_low and state.swing_low.level < current_price:
                    pool.append(state.swing_low.level)
                in_sweep = any(c.low < lvl <= c.close for lvl in pool)
                sweep_wick = c.low
            else:
                pool = [h for h in (getattr(state, 'equal_highs', None) or []) if h > current_price]
                if state.swing_high and state.swing_high.level > current_price:
                    pool.append(state.swing_high.level)
                in_sweep = any(c.high > lvl >= c.close for lvl in pool)
                sweep_wick = c.high

    # Optional ENTRY TRIGGER / confirmation (config-gated, default OFF → unchanged behaviour). Without it,
    # a plan fires the instant price sits in the zone — i.e. catching a falling knife, the main reason the
    # SMC fade loses. When enabled, require the latest completed candle to REJECT the zone in the trade's
    # direction before producing a tradeable plan: for a LONG, a bullish candle that closed in the upper
    # part of its range (buyers rejected the lows); for a SHORT, the mirror. Until that confirmation the
    # setup is still surfaced (side + in_fresh_ob) but carries no entry/stop/target, so it is journaled yet
    # not auto-traded. Shared with live trading, hence default off.
    if bool(config.get('smc_require_confirmation', False)):
        candles = getattr(state, 'candles', None) or []
        if not candles:
            return {'side': side, 'in_fresh_ob': in_fresh_ob}
        c = candles[-1]
        rng = (c.high - c.low) or 1e-9
        frac = float(config.get('smc_confirmation_close_frac', 0.5) or 0.5)
        if side == 'LONG':
            confirmed = (c.close > c.open) and (c.close >= c.low + frac * rng)
        else:
            confirmed = (c.close < c.open) and (c.close <= c.high - frac * rng)
        if not confirmed:
            return {'side': side, 'in_fresh_ob': in_fresh_ob}

    # NEW-LOGIC TRIGGER (use_level_engine ON): require a fresh ORDER-BLOCK TAP — the SMC entry EVENT,
    # the analogue of ORB's retest. Entering 'somewhere in the zone' at CMP with no OB is exactly why
    # SMC entries were arbitrary. No tap -> surfaced as a watch item, never auto-traded.
    if level_engine.enabled(config) and not in_fresh_ob and not in_sweep:
        return {'side': side, 'in_fresh_ob': False, 'confluence': False}

    atr = state.atr or 0.0
    buf = max(atr * 0.1, current_price * 0.0005)  # small cushion beyond the block
    # No-OB fallback: stop a configurable ATR multiple from entry (or 1% if ATR is unavailable).
    atr_mult = float(config.get('auto_trade_smc_atr_stop_mult', 1.5) or 1.5)
    atr_stop_dist = (atr * atr_mult) if atr > 0 else (current_price * 0.01)
    # Stop placement mode. 'ob_atr' (default): order-block edge when inside one, else a flat ATR
    # distance. 'structure': order-block edge, else just beyond the nearest swing (the real
    # invalidation level, the way a discretionary trader places it), ATR only as a last resort.
    stop_mode = str(config.get('smc_stop_mode', 'ob_atr') or 'ob_atr')
    swing_lo = state.swing_low.level if state.swing_low else None
    swing_hi = state.swing_high.level if state.swing_high else None
    # Optional ATR stop FLOOR (config-gated, default OFF → unchanged behaviour). On 5-minute bars the
    # order-block-edge / structure stop can sit inside the noise band (~0.2-0.5%), so nearly every SMC
    # trade stops out on normal wiggle. When enabled, the stop is widened to AT LEAST
    # smc_atr_stop_floor_mult × the symbol's DAILY ATR (state.info.daily_atr_pct) — a noise-clearing
    # minimum — while a naturally-wider structural stop is kept as-is. Shared with live trading, so this
    # stays off unless a run/settings explicitly turns it on.
    floor_dist = 0.0
    if bool(config.get('smc_atr_stop_floor', False)):
        daily_atr_pct = getattr(state.info, 'daily_atr_pct', 0) or 0
        floor_mult = float(config.get('smc_atr_stop_floor_mult', 0.5) or 0.5)
        floor_dist = current_price * (daily_atr_pct / 100.0) * floor_mult
    # What actually SET the stop (label only - the stop itself is unchanged): 'order_block' (block edge),
    # 'structure' (beyond the swing), 'atr' (flat ATR distance, no block), then possibly overridden by
    # 'atr_floor' (the daily-ATR minimum was wider) and 'liquidity' (beyond the equal-level / swing pool
    # was wider still). Notes and order labels must say this, not assume "OB stop".
    stop_basis = stop_level = None
    if _fix_on(config, 'smc_structural_pricing'):
        stop, stop_source, stop_basis, stop_level = _structural_stop(
            state, side, current_price, ob if in_fresh_ob else None, sweep_wick if in_sweep else None,
            buf, atr, atr_stop_dist, stop_mode, floor_dist, bool(config.get('smc_stop_beyond_liquidity', False)))
        target = _plan_target(state, side, current_price)
    elif side == 'LONG':
        if in_fresh_ob:
            stop, stop_source = ob.low - buf, 'order_block'
        elif stop_mode == 'structure' and swing_lo is not None and swing_lo < current_price:
            stop, stop_source = swing_lo - buf, 'structure'
        else:
            stop, stop_source = current_price - atr_stop_dist, 'atr'
        if floor_dist > 0 and current_price - floor_dist < stop:
            stop, stop_source = current_price - floor_dist, 'atr_floor'   # at least floor_dist below entry
        if bool(config.get('smc_stop_beyond_liquidity', False)):
            # Place the stop BEYOND the sell-side liquidity pool (equal-lows / swing-low — where the crowd's
            # stops cluster) so a liquidity SWEEP that spikes through it and reverses doesn't stop us out
            # (the ABB case). Only ever widens the stop.
            pool = [l for l in (getattr(state, 'equal_lows', None) or []) if l < current_price]
            if swing_lo is not None and swing_lo < current_price:
                pool.append(swing_lo)
            if pool and min(pool) - buf < stop:
                stop, stop_source = min(pool) - buf, 'liquidity'
        # Target = the nearest equal-high liquidity or swing high above; the range extreme if none.
        tc = [l for l in (getattr(state, 'equal_highs', None) or []) if l > current_price]
        if state.swing_high and state.swing_high.level > current_price:
            tc.append(state.swing_high.level)
        target = min(tc) if tc else state.trailing_high
    else:  # SHORT
        if in_fresh_ob:
            stop, stop_source = ob.high + buf, 'order_block'
        elif stop_mode == 'structure' and swing_hi is not None and swing_hi > current_price:
            stop, stop_source = swing_hi + buf, 'structure'
        else:
            stop, stop_source = current_price + atr_stop_dist, 'atr'
        if floor_dist > 0 and current_price + floor_dist > stop:
            stop, stop_source = current_price + floor_dist, 'atr_floor'   # at least floor_dist above entry
        if bool(config.get('smc_stop_beyond_liquidity', False)):
            # Stop BEYOND the buy-side liquidity pool (equal-highs / swing-high) so a sweep that spikes
            # through it and reverses doesn't stop the short out. Only ever widens the stop.
            pool = [l for l in (getattr(state, 'equal_highs', None) or []) if l > current_price]
            if swing_hi is not None and swing_hi > current_price:
                pool.append(swing_hi)
            if pool and max(pool) + buf > stop:
                stop, stop_source = max(pool) + buf, 'liquidity'
        # Mirror for a SHORT: nearest equal-low liquidity or swing low below; the range extreme if none.
        tc = [l for l in (getattr(state, 'equal_lows', None) or []) if l < current_price]
        if state.swing_low and state.swing_low.level < current_price:
            tc.append(state.swing_low.level)
        target = max(tc) if tc else state.trailing_low

    plan = {'side': side, 'in_fresh_ob': in_fresh_ob, 'in_sweep': in_sweep}
    # Rule D facts (the order engine gates on them when smc_rule_d is on): the tapped block's visits and
    # the side of today's VWAP. No block = no visit count, so rule D skips it.
    # Not trusted (both None -> rule D skips) while today's bars are incomplete: the restart window the
    # engine flags as rvol_incomplete, or any hole in today's bars from 09:15.
    _cs = getattr(state, 'candles', None) or []
    _whole = not getattr(state, 'rvol_incomplete', False) and today_bars_whole(_cs)
    plan['ob_touches'] = ob_visits(_cs, ob) if (ob is not None and _whole) else None
    plan['vwap_pct'] = vwap_side_pct(_cs, side) if _whole else None
    if stop is None or target is None:
        return plan
    risk = abs(current_price - stop)
    reward = abs(target - current_price)
    if risk <= 0 or reward <= 0:
        return plan
    cost_pct = float(config.get('estimated_roundtrip_cost_pct', 0.15) or 0.0)
    net_reward = reward - (current_price * cost_pct / 100.0)
    plan.update({
        'entry': round(current_price, 2),
        'stop': round(stop, 2),
        'target': round(target, 2),
        'rr': round(net_reward / risk, 2),
        'stop_source': stop_source,
    })
    if stop_basis is not None:
        # what the trade's invalidation is (order block / sweep / structure / atr) and its level, whatever
        # finally set the stop (stop_source: the same, or 'liquidity' / 'atr_floor' when those were wider)
        plan['stop_basis'] = stop_basis
        plan['stop_level'] = None if stop_level is None else round(stop_level, 2)
    # Whether the trade is with a STRONG swing level (short into a strong high / long off a strong low).
    # Shown on the radar as information; it is not a gate.
    _kh, _kl = key_levels(state)
    plan['strong_level'] = bool(
        (side == 'SHORT' and _kh and getattr(_kh, 'is_strong', False))
        or (side == 'LONG' and _kl and getattr(_kl, 'is_strong', False)))
    if level_engine.enabled(config):
        plan['confluence'] = True   # a priced OB-tap / sweep plan is tradeable (key kept for the consumers)
    return plan


def _empty_breakdown(error: str) -> dict:
    return {'zone_score': 0, 'key_level_score': 0, 'order_block_score': 0, 'fvg_score': 0,
            'liquidity_score': 0, 'structure_score': 0, 'recency_score': 0, 'raw_total': 0,
            'final_score': 0, 'details': {'error': error}}


def _pivot_recency(now, pivot, details: list) -> int:
    age_h = (now - pivot.time).total_seconds() / 3600
    age_d = age_h / 24
    if age_h < 2:
        details.append('Pivot < 2hrs (+10)')
        return 10
    if age_h < 6:
        details.append('Pivot < 6hrs (+7)')
        return 7
    if age_d < 1:
        details.append('Pivot < 1day (+5)')
        return 5
    if age_d < 2:
        details.append('Pivot < 2days (+3)')
        return 3
    if age_d < 5:
        details.append(f'Pivot {age_d:.1f}days (0)')
        return 0
    details.append('Pivot old (-5)')
    return -5


def calculate_smc_score_with_breakdown(state: SMCSymbolState, current_price: float) -> Tuple[int, Dict[str, any]]:
    """THE SMC opportunity score (0-100) and its breakdown - one implementation (audit S-B3: the breakdown
    used to be a separate copy that disagreed with the score on 55% of setups).

    Components (raw total capped to 0..100):
      zone_score         PREMIUM/DISCOUNT 25-35 by depth into the zone; EQUILIBRIUM 15
      key_level_score    distance to the swing high (premium) / swing low (discount): <0.5% 30/20, <1% 25/15,
                         <2% 20/10, farther 5/2 (strong/weak)
      order_block_score  the best of the last 5 fresh blocks, capped 20. LuxAlgo's blocks carry no strength
                         (0): in the block's body 10 when aligned with the zone, 5 when not; elsewhere in the
                         block 5; near it nothing. (The strength tiers - 20/15 in the body, 10 in range,
                         8 x strength near - only apply to the legacy detector's blocks, which have one.)
      fvg_score          the best of the last 10 unfilled gaps, capped 15: inside 15/10/5 by gap size (x0.6
                         when not aligned); within 0.5% 8/5
      liquidity_score    equal highs above a discount / equal lows below a premium: <1% 10, <2% 7, else 4
      structure_score    the latest break (`latest_break` with smc_incremental_structure) aligned with the
                         zone 10, otherwise 5
      recency_score      swing pivot age (+10..-5) + zone entry age (<15m +5, <30m +3, <60m +1), on the
                         latest candle's clock
    """
    if not state.trailing_high or not state.trailing_low:
        return 0, _empty_breakdown('No trailing high/low available')

    _zhi, _zlo = zone_range(state, current_price)
    zones = calculate_zones(_zhi, _zlo) if _zhi is not None and _zlo is not None else []
    current_zone = get_current_zone(current_price, zones)
    if not current_zone:
        return 0, _empty_breakdown('Price not in any zone')

    details: dict = {}
    zt = current_zone.zone_type

    # === 1. ZONE ===
    _zone_span = (current_zone.high - current_zone.low) or 1e-9   # guard: zero-width zone
    if zt == 'PREMIUM':
        zone_depth = (current_price - current_zone.low) / _zone_span
        zone_score = int(25 + (zone_depth * 10))
        details['zone'] = f"Premium (depth: {zone_depth:.1%})"
    elif zt == 'DISCOUNT':
        zone_depth = (current_zone.high - current_price) / _zone_span
        zone_score = int(25 + (zone_depth * 10))
        details['zone'] = f"Discount (depth: {zone_depth:.1%})"
    else:
        zone_score = 15
        details['zone'] = 'Equilibrium'

    # === 2. KEY LEVEL ===
    proximity_bonus = 0
    _kh, _kl = key_levels(state)
    piv = _kh if zt == 'PREMIUM' else _kl if zt == 'DISCOUNT' else None
    if piv:
        distance_pct = abs(current_price - piv.level) / piv.level
        if distance_pct < 0.005:
            proximity_bonus = 30 if piv.is_strong else 20
        elif distance_pct < 0.01:
            proximity_bonus = 25 if piv.is_strong else 15
        elif distance_pct < 0.02:
            proximity_bonus = 20 if piv.is_strong else 10
        else:   # >2% away: a distant level shouldn't inflate the score (fix 2026-11-23)
            proximity_bonus = 5 if piv.is_strong else 2
        details['key_level'] = (f"{'Strong' if piv.is_strong else 'Weak'} "
                                f"{'High' if zt == 'PREMIUM' else 'Low'} ({distance_pct:.2%} away)")
    else:
        details['key_level'] = 'None'

    # === 3. ORDER BLOCK === (credit the STRONGEST qualifying block, fix 2026-11-23)
    ob_bonus, ob_detail = 0.0, None
    for ob in state.order_blocks[-5:]:
        if ob.mitigated:
            continue
        cand, detail = 0.0, None
        in_body_zone = (ob.body_low is not None and ob.body_high is not None
                        and ob.body_low <= current_price <= ob.body_high)
        aligned = (zt == 'PREMIUM' and ob.bias == 'BEARISH') or (zt == 'DISCOUNT' and ob.bias == 'BULLISH')
        kind = str(getattr(ob, 'block_type', '') or '').lower()
        if in_body_zone:
            base_score = 20 if ob.strength > 0.7 else (15 if ob.strength > 0.5 else 10)
            cand = base_score if aligned else base_score * 0.5
            detail = f"In {ob.bias} {kind} OB body ({'aligned' if aligned else 'not aligned'})"
        elif ob.low <= current_price <= ob.high:
            cand = 10 if ob.strength > 0.6 else 5
            detail = f"In {ob.bias} {kind} OB range"
        elif ob.low > 0 and current_price > 0 and ob.strength > 0:   # no strength (LuxAlgo block): no credit
            distance_pct = min(abs(current_price - ob.low) / current_price,
                               abs(current_price - ob.high) / current_price)
            if distance_pct < 0.005:
                cand = 8 * ob.strength
                detail = f"Near {ob.bias} OB ({distance_pct:.2%})"
        if cand > ob_bonus:
            ob_bonus, ob_detail = cand, detail
    details['order_blocks'] = ob_detail or 'None fresh/aligned'

    # === 3B. FAIR VALUE GAP === (STRONGEST qualifying gap, audit fix B 2026-12-02)
    fvg_bonus, fvg_detail = 0.0, None
    for fvg in (getattr(state, 'fair_value_gaps', None) or [])[-10:]:
        if fvg.filled:
            continue
        cand, detail = 0.0, None
        if fvg.low <= current_price <= fvg.high:
            base_score = 15 if fvg.gap_size_pct > 1.0 else (10 if fvg.gap_size_pct > 0.5 else 5)
            if (zt == 'PREMIUM' and fvg.bias == 'BEARISH') or (zt == 'DISCOUNT' and fvg.bias == 'BULLISH'):
                cand, detail = base_score, f"In {fvg.bias} FVG ({fvg.gap_size_pct:.2f}%, aligned)"
            else:
                cand, detail = base_score * 0.6, f"In {fvg.bias} FVG ({fvg.gap_size_pct:.2f}%, not aligned)"
        elif fvg.low > 0:
            distance_pct = min(abs(current_price - fvg.low) / current_price,
                               abs(current_price - fvg.high) / current_price)
            if distance_pct < 0.005:
                cand, detail = (8 if fvg.gap_size_pct > 0.5 else 5), f"Near {fvg.bias} FVG ({distance_pct:.2%})"
        if cand > fvg_bonus:
            fvg_bonus, fvg_detail = cand, detail
    details['fvg'] = fvg_detail or 'None unfilled'

    # === 3C. EQUAL HIGHS / LOWS - liquidity the setup is drawn to ===
    eq_bonus = 0
    if zt == 'DISCOUNT' and getattr(state, 'equal_highs', None):
        above = [lvl for lvl in state.equal_highs if lvl > current_price]
        if above:
            dist = (min(above) - current_price) / current_price
            eq_bonus = 10 if dist < 0.01 else (7 if dist < 0.02 else 4)
            details['liquidity'] = f'Equal highs {dist:.2%} above'
    elif zt == 'PREMIUM' and getattr(state, 'equal_lows', None):
        below = [lvl for lvl in state.equal_lows if lvl < current_price]
        if below:
            dist = (current_price - max(below)) / current_price
            eq_bonus = 10 if dist < 0.01 else (7 if dist < 0.02 else 4)
            details['liquidity'] = f'Equal lows {dist:.2%} below'
    details.setdefault('liquidity', 'None')

    # === 4. STRUCTURE ===
    structure_score = 0
    if state.structures:
        rs = _score_break(state)      # latest by candle time when smc_incremental_structure is on
        if (zt == 'PREMIUM' and rs.bias == 'BEARISH') or (zt == 'DISCOUNT' and rs.bias == 'BULLISH'):
            structure_score = 10
            details['structure'] = f"{rs.bias} {rs.structure_type} (aligned)"
        elif rs.bias in ('BEARISH', 'BULLISH'):
            structure_score = 5
            details['structure'] = f"{rs.bias} {rs.structure_type}"
    else:
        details['structure'] = 'None'

    # === 5. RECENCY === (aged against the LATEST CANDLE, audit fix A 2026-12-02)
    now = state.candles[-1].at if getattr(state, 'candles', None) else now_ist()
    recency_bonus = 0
    rdet: list = []
    if piv:
        recency_bonus += _pivot_recency(now, piv, rdet)
    if state.zone_entry_time:
        zone_entry_age = (now - state.zone_entry_time).total_seconds() / 60
        if zone_entry_age < 15:
            recency_bonus += 5
            rdet.append('Zone entry < 15min (+5)')
        elif zone_entry_age < 30:
            recency_bonus += 3
            rdet.append('Zone entry < 30min (+3)')
        elif zone_entry_age < 60:
            recency_bonus += 1
            rdet.append('Zone entry < 1hr (+1)')
    details['recency'] = ', '.join(rdet) if rdet else 'No bonus'

    # (the same order of addition the score always used)
    score = 0
    score += zone_score
    score += proximity_bonus
    score += min(ob_bonus, 20)
    score += min(fvg_bonus, 15)
    score += min(eq_bonus, 10)
    score += structure_score
    score += recency_bonus
    final_score = max(0, min(score, 100))
    return final_score, {
        'zone_score': zone_score, 'key_level_score': proximity_bonus, 'order_block_score': min(ob_bonus, 20),
        'fvg_score': min(fvg_bonus, 15), 'liquidity_score': min(eq_bonus, 10), 'structure_score': structure_score,
        'recency_score': recency_bonus, 'raw_total': score, 'final_score': final_score, 'details': details}


def calculate_smc_score(state: SMCSymbolState, current_price: float) -> int:
    """The SMC opportunity score (0-100): `calculate_smc_score_with_breakdown` without the breakdown."""
    return calculate_smc_score_with_breakdown(state, current_price)[0]


def score_bucket_report(samples) -> list:
    """Aggregate realised performance by SMC entry-score bucket — the tool to VALIDATE (or kill) the
    auto-trade score threshold using our OWN closed trades, instead of trusting that score>=80 means
    an edge (docs/PAPER_LIVE_PARITY.md G6). Pure/testable.

    `samples`: iterable of dicts with 'score' (entry score), 'result_r' (realised R, may be None) and
    'pnl' (realised ₹, may be None). Returns bucket summaries ordered low->high, each with n (trade
    count), win_rate (share with R>0), avg_r, and total_pnl. A healthy score should show avg_r and
    win_rate RISING across buckets; if 70-79 matches 80-89, the 80 gate isn't buying anything."""
    edges = [(0, 59), (60, 69), (70, 79), (80, 89), (90, 100)]
    samples = list(samples)
    out = []
    for lo, hi in edges:
        rs = [s for s in samples if s.get('score') is not None and lo <= int(s['score']) <= hi]
        rr = [float(s['result_r']) for s in rs if s.get('result_r') is not None]
        pnl = [float(s['pnl']) for s in rs if s.get('pnl') is not None]
        wins = sum(1 for v in rr if v > 0)
        out.append({
            'bucket': f'{lo}-{hi}', 'n': len(rs),
            'win_rate': round(wins / len(rr), 3) if rr else None,
            'avg_r': round(sum(rr) / len(rr), 3) if rr else None,
            'total_pnl': round(sum(pnl), 2) if pnl else 0.0,
        })
    return out


class SMCEngine:
    """Engine for Smart Money Concepts analysis across multiple symbols"""

    # Which clock says what "today" is for the radar's confluence figures. 'wall': the REAL scanner (radar/service.py
    # sets it) - today is the IST calendar day once its session has opened, even when the process stayed up from the
    # previous session. 'candles' (default: practice replays, backtests, fidelity runs on past dates): the date of
    # the latest candle processed.
    session_clock = 'candles'

    def _confluence_session_date(self, state):
        if self.session_clock == 'wall':
            from .utils import is_market_day
            now = now_ist()
            opened = now.strftime('%H:%M') >= str(self.config.get('session_open') or '09:15')
            return now.date() if (opened and is_market_day(now.date())) else None
        return getattr(state, 'live_session_date', None) or now_ist().date()

    def __init__(self, instruments: list[Instrument], config: dict):
        self.config = config
        self.lock = threading.RLock()
        self.states: dict[str, SMCSymbolState] = {
            info.symbol: SMCSymbolState(info=info)
            for info in instruments
        }
        for st in self.states.values():
            st.latest_break_by_time = incremental_structure_on(config)
        # Keep more candles for proper swing detection (50 left + 50 right + buffer)
        self.max_candles = 150

    def _remember_volumes(self, state: SMCSymbolState, candles: list[Candle]) -> None:
        """Keep the per-session volumes of `candles` for the RVOL baseline (state.vol_sessions), which
        the trimmed candle buffer cannot provide. Display context only; it must never break the engine."""
        try:
            from .rvol import RvolConfig, absorb_sessions
            keep = RvolConfig.from_config(self.config, mode=self.config.get('smc_rvol_mode')).length + 1
            hh, mm = str(self.config.get('open_range_start') or '09:15').split(':')[:2]
            if absorb_sessions(state.vol_sessions, candles, keep, open_minute=int(hh) * 60 + int(mm)):
                state.rvol_cache.clear()
        except Exception:
            pass

    def set_rvol_baseline(self, symbol: str, baseline: Optional[dict]) -> None:
        """Give a stock the live scanner's RVOL baseline (radar.rvol.build_baseline: the last `rvol_length`
        regular sessions, built from ~40 days of history - the same dict the ORB engine holds). The SMC seed
        is only a few sessions, so without this SMC's baseline was 2-4 sessions instead of the configured
        lookback. Used by the confluence stack while it was built for the session being scanned."""
        with self.lock:
            st = self.states.get(symbol)
            if st is not None:
                st.rvol_baseline = baseline or None

    def add_unbarred_volume(self, symbol: str, at, volume: float) -> None:
        """Volume traded during a feed outage, which the tick builder put in no bar (it would have inflated the
        first bar after the outage); it still belongs to the day's cumulative total, from the bar `at` on."""
        with self.lock:
            st = self.states.get(symbol)
            if st is not None and volume and volume > 0:
                # The bar the outage started in may already have been corrected to its official copy, which holds
                # the outage's first part (the volume after that bar's last live tick) - booked here too.
                prev = [c.at for c in st.candles if c.at < at and c.at.date() == at.date()]
                if prev:
                    pe = st.official_extra.pop(prev[-1], 0) or 0
                    take = min(float(volume), float(pe))
                    volume = float(volume) - take
                st.official_extra = {t: v for t, v in st.official_extra.items() if t.date() == at.date()}
                if volume > 0:
                    st.unbarred = [(t, v) for t, v in st.unbarred if t.date() == at.date()] + [(at, float(volume))]

    def clear_unbarred(self, symbol: str, upto) -> None:
        """Official candles up to and including the bar at `upto` were merged: they hold that volume already."""
        with self.lock:
            st = self.states.get(symbol)
            if st is not None:
                st.unbarred = [(t, v) for t, v in st.unbarred if t > upto]

    def mark_rvol_incomplete(self, symbol: str, flag: bool) -> None:
        with self.lock:
            st = self.states.get(symbol)
            if st is not None:
                st.rvol_incomplete = bool(flag)

    def load_historical_candles(self, symbol: str, candles: list[Candle]):
        """Pre-load historical candles for a symbol to enable proper swing detection"""
        with self.lock:
            if symbol not in self.states:
                return

            state = self.states[symbol]
            # Sort by time and keep most recent candles
            all_candles = sorted(candles, key=lambda c: c.at)
            # RVOL baseline: remember each session's volumes from the FULL history before the trim below.
            self._remember_volumes(state, all_candles)
            # Swing / internal structure is STATE, seeded from the FULL history handed in (before the trim
            # below) and then advanced candle by candle - never re-derived from the trimmed buffer.
            if incremental_structure_on(self.config):
                self._seed_structure(state, all_candles)
            state.candles = all_candles[-self.max_candles:] if len(all_candles) > self.max_candles else all_candles

            # Initialize trailing extremes from historical data
            if state.candles:
                highs = [c.high for c in state.candles]
                lows = [c.low for c in state.candles]
                state.trailing_high = max(highs)
                state.trailing_low = min(lows)
                # Find when these extremes occurred
                for c in reversed(state.candles):
                    if c.high == state.trailing_high:
                        state.trailing_high_time = c.at
                    if c.low == state.trailing_low:
                        state.trailing_low_time = c.at

            # Calculate initial ATR
            state.atr = calculate_atr(state.candles)

            # Initial analysis if we have enough data
            if len(state.candles) >= 101:  # Minimum for swing detection with size=50
                self._analyze_symbol(state)

    def _seed_structure(self, state: SMCSymbolState, all_candles: list[Candle]) -> None:
        """(Re)build the symbol's structure state from a time-ordered history.

        `state.structure` is the state as of the latest candle; `state.structure_anchor` is the same state
        as of just BEFORE the first candle of the 150-candle buffer. The anchor exists because several
        callers re-seed from the buffer itself (today's restored bars after a restart, a late start's
        official candles, the under-seed top-up: `buffer + new bars` -> load_historical_candles). Without
        it such a re-seed would start blind at the buffer's first candle - the very defect this state
        removes. So: a history that starts exactly where the buffer starts continues from the anchor;
        any other history (longer, or unrelated) is taken as the whole truth and starts fresh.

        Either way the result is what a continuous run over the same candles holds. What it cannot know is
        anything BEFORE the first candle ever handed in: the morning seed is `smc_seed_days` (default 90 calendar
        days, ~60 sessions; radar.service.smc_seed_days), which is enough for the structure, the trailing extremes
        and ta.atr(200) to equal a long chart's (measured: no difference against the full history)."""
        anchor = None
        prev_anchor = getattr(state, 'structure_anchor', None)
        if (prev_anchor is not None and prev_anchor.count and state.candles and all_candles
                and all_candles[0].at == state.candles[0].at):
            anchor = prev_anchor.copy()
        if anchor is None:
            anchor = smc_luxalgo.StructureState(**structure_state_kwargs(self.config))
        cut = max(0, len(all_candles) - self.max_candles)
        for c in all_candles[:cut]:
            anchor.update(c)
        head = anchor.copy()
        for c in all_candles[cut:]:
            head.update(c)
        state.structure_anchor, state.structure = anchor, head

    def _sync_structure(self, state: SMCSymbolState) -> None:
        """Bring the structure state up to the buffer's latest candle. Normally a no-op or one candle (the
        one `process_candle` just appended). A buffer that was put together some other way (tests, tools
        assigning `state.candles` directly) is seeded from what it holds."""
        tracker = getattr(state, 'structure', None)
        if not state.candles:
            return
        last = state.candles[-1].at
        if tracker is None or tracker.last_at is None or tracker.last_at > last:
            state.structure_anchor = None
            self._seed_structure(state, list(state.candles))
            return
        if tracker.last_at < last:
            for c in state.candles:
                if c.at > tracker.last_at:
                    tracker.update(c)

    def _analyze_symbol(self, state: SMCSymbolState):
        """Internal method to analyze a symbol's candles for SMC patterns"""
        # Issue #6 faithful LuxAlgo detectors (default ON). Flag off → the legacy approximations.
        faithful = bool(self.config.get('smc_faithful_detectors', True))
        # smc_incremental_structure (default OFF): structure as state seeded from the full history. OFF = the
        # previous per-candle re-derivation from the 150-candle buffer, exactly as before.
        incremental = incremental_structure_on(self.config)
        state.latest_break_by_time = incremental
        if incremental:
            self._sync_structure(state)       # the structure state advances with EVERY candle, gate or not

        if len(state.candles) < 101:  # Need 101 candles for proper swing detection (50+1+50)
            return

        # Update ATR
        state.atr = calculate_atr(state.candles)

        # Detect pivots — LuxAlgo leg method (from the incremental structure state: the pivots, trend and
        # breaks the same detector yields on the FULL candle history), or the legacy symmetric fractal.
        if incremental:
            tr = state.structure
            state.swing_high, state.swing_low = tr.swing.last_high, tr.swing.last_low
            if _fix_on(self.config, 'smc_luxalgo_strong_weak'):
                # LuxAlgo (audit S-A5): Strong/Weak High is drawn at the swing TRAILING top (the last swing pivot
                # high, extended by every later high), STRONG while the swing trend is bearish (the high that
                # started the down-move is protected), WEAK while bullish (expected to be taken); the low mirrors
                # it at the trailing bottom. `key_levels` reads these.
                state.key_high = (SMCPivot(level=tr.top, time=tr.top_at, bar_index=0, pivot_type='HIGH',
                                           is_strong=tr.trend == 'BEARISH') if tr.top is not None else None)
                state.key_low = (SMCPivot(level=tr.bottom, time=tr.bottom_at, bar_index=0, pivot_type='LOW',
                                          is_strong=tr.trend == 'BULLISH') if tr.bottom is not None else None)
            else:
                state.key_high = state.key_low = None
            # else strong/weak keeps its previous meaning (beyond the previous pivot of its kind; the first
            # pivot since the seed is "strong"), evaluated in the tracker so a restart agrees.
            # Session dealing range for premium/discount (smc_zone_swing_size; audit S-A4)
            if tr.zone is not None and tr.zone_day is not None:
                state.zone_hi, state.zone_lo, state.zone_day = tr.zone_top, tr.zone_bottom, tr.zone_day
            else:
                state.zone_hi = state.zone_lo = state.zone_day = None
            swing_high = swing_low = None                     # (the legacy update below does not apply)
            internal_high, internal_low = tr.internal.last_high, tr.internal.last_low
        elif faithful:
            swing_high, swing_low = smc_luxalgo.pivots(state.candles, 50)
            internal_high, internal_low = smc_luxalgo.pivots(state.candles, 5)
        else:
            swing_high, swing_low = detect_pivot(state.candles, size=50)
            internal_high, internal_low = detect_pivot(state.candles, size=5)

        # Update swing pivots — only on a genuinely new pivot; tag strong/weak vs the previous.
        if swing_high:
            is_new_pivot = (state.swing_high is None or
                            state.swing_high.time != swing_high.time or
                            state.swing_high.level != swing_high.level)
            if is_new_pivot:
                swing_high.is_strong = (state.swing_high is None or swing_high.level > state.swing_high.level)
                state.swing_high = swing_high
                if not faithful:   # legacy OB = per-pivot; faithful OB regenerated from structure below
                    ob = detect_order_block_enhanced(state.candles, swing_high, 'BEARISH')
                    if ob:
                        state.order_blocks.append(ob)
                        if len(state.order_blocks) > 10:
                            state.order_blocks.pop(0)

        if swing_low:
            is_new_pivot = (state.swing_low is None or
                            state.swing_low.time != swing_low.time or
                            state.swing_low.level != swing_low.level)
            if is_new_pivot:
                swing_low.is_strong = (state.swing_low is None or swing_low.level < state.swing_low.level)
                state.swing_low = swing_low
                if not faithful:
                    ob = detect_order_block_enhanced(state.candles, swing_low, 'BULLISH')
                    if ob:
                        state.order_blocks.append(ob)
                        if len(state.order_blocks) > 10:
                            state.order_blocks.pop(0)

        # Update internal pivots (change more frequently)
        if internal_high:
            state.internal_high = internal_high
        if internal_low:
            state.internal_low = internal_low

        # Order blocks — faithful: the extreme parsed bar within each structure-break leg, with LuxAlgo
        # mitigation. LuxAlgo shows BOTH internal (size 5) and swing (size 50) OBs; swing-only is far too
        # sparse to ever tap, so include both (internal first, then swing), most-recent kept.
        # They come from the structure state, so a swing block is anchored to a REAL swing break and its
        # mitigation ("fresh") is LuxAlgo's rule alone: dead once price trades through its far edge.
        if incremental:
            # copies: the per-tick freshness pass (legacy, or the LuxAlgo tick rule) marks the radar's blocks,
            # never the structure state's own (which LuxAlgo's rule keeps at each candle close)
            obs = [copy.copy(b) for b in state.structure.internal.blocks] + \
                  [copy.copy(b) for b in state.structure.swing.blocks]
            obs.sort(key=lambda b: b.time)
            state.order_blocks = obs[-15:]
        elif faithful:
            obs = smc_luxalgo.order_blocks(state.candles, 5) + smc_luxalgo.order_blocks(state.candles, 50)
            obs.sort(key=lambda b: b.time)
            state.order_blocks = obs[-15:]

        # Fair Value Gaps
        if len(state.candles) >= 3:
            new_fvgs = (smc_luxalgo.fair_value_gaps(state.candles) if faithful
                        else detect_fair_value_gaps(state.candles))
            state.fair_value_gaps = new_fvgs or []
            if state.fair_value_gaps:
                update_fvg_fill_status(state.fair_value_gaps, state.candles)

        # Structure (BOS / CHoCH) + EQH/EQL liquidity (faithful)
        if incremental:
            # The last 10 breaks the chart shows - swing (size 50) and internal (size 5; one that merely
            # re-breaks the current swing level is skipped, LuxAlgo's extraCondition) - in candle-time order,
            # rebuilt from the structure state each candle: nothing phantom, nothing back-dated, and a
            # restart lists the same breaks a continuous run does.
            state.trend = state.structure.trend
            shown = state.structure.shown_breaks()
            recent = shown[-10:]
            if state.structure.swing.breaks and not any(not x['internal'] for x in recent):
                # many internal breaks since the last swing break: it stays listed (oldest entry gives way)
                recent = [dict(state.structure.swing.breaks[-1], internal=False)] + recent[-9:]
            state.structures = [SMCStructure(structure_type=x['kind'], bias=x['bias'], level=x['level'],
                                             time=x['time'], internal=x['internal'])
                                for x in recent]
            # Equal highs / lows (liquidity) — LuxAlgo size 3, threshold 0.1 × ATR. A pool that price has
            # since traded through is no longer resting liquidity: retired (it must not be a target, a
            # sweep trigger or part of the stop pool).
            if state.structure.equal is not None:
                # LuxAlgo (audit S-A8): tolerance 0.1 x ta.atr(200) at the confirming bar, over the full
                # history the structure state has seen; a pool is dropped once a candle before the latest
                # has traded through it (the latest candle is the possible sweep candle: it still sees it).
                last_at = state.candles[-1].at
                state.equal_highs = state.structure.live_pools('HIGH', last_at)[-10:]
                state.equal_lows = state.structure.live_pools('LOW', last_at)[-10:]
            else:
                eqh, eql = smc_luxalgo.equal_highs_lows(state.candles, 3, 0.1, state.atr)
                eqh = smc_luxalgo.retire_traded_through(eqh, state.candles, 'HIGH')
                eql = smc_luxalgo.retire_traded_through(eql, state.candles, 'LOW')
                state.equal_highs = [lvl for _, lvl in eqh][-10:]
                state.equal_lows = [lvl for _, lvl in eql][-10:]
        elif faithful:
            breaks = list(smc_luxalgo.structure_breaks(state.candles, 50))
            if breaks:
                last = breaks[-1]
                btime = state.candles[last['index']].at
                state.trend = last['bias']
                if not any((not s.internal) and s.time == btime for s in state.structures):
                    state.structures.append(SMCStructure(structure_type=last['kind'], bias=last['bias'],
                                                         level=last['level'], time=btime, internal=False))
                    if len(state.structures) > 10:
                        state.structures.pop(0)
            # Internal structure (size 5) — the earlier shift-of-character; skip when it coincides with
            # the swing level (LuxAlgo's extraCondition).
            internal_breaks = list(smc_luxalgo.structure_breaks(state.candles, 5))
            if internal_breaks:
                li = internal_breaks[-1]
                itime = state.candles[li['index']].at
                swing_lvl = (state.swing_high.level if li['bias'] == 'BULLISH' and state.swing_high
                             else state.swing_low.level if state.swing_low else None)
                if li['level'] != swing_lvl and not any(s.internal and s.time == itime for s in state.structures):
                    state.structures.append(SMCStructure(structure_type=li['kind'], bias=li['bias'],
                                                         level=li['level'], time=itime, internal=True))
                    if len(state.structures) > 10:
                        state.structures.pop(0)
            # Equal highs / lows (liquidity) — LuxAlgo size 3, threshold 0.1 × ATR.
            eqh, eql = smc_luxalgo.equal_highs_lows(state.candles, 3, 0.1, state.atr)
            state.equal_highs = [lvl for _, lvl in eqh][-10:]
            state.equal_lows = [lvl for _, lvl in eql][-10:]
        elif len(state.candles) >= 2:
            current_candle = state.candles[-1]
            prev_candle = state.candles[-2]
            if state.swing_high and current_candle.close > state.swing_high.level > prev_candle.close:
                state.structures.append(SMCStructure(
                    structure_type='BOS' if state.trend == 'BULLISH' else 'CHOCH', bias='BULLISH',
                    level=state.swing_high.level, time=current_candle.at))
                state.trend = 'BULLISH'
                if len(state.structures) > 10:
                    state.structures.pop(0)
            if state.swing_low and current_candle.close < state.swing_low.level < prev_candle.close:
                state.structures.append(SMCStructure(
                    structure_type='BOS' if state.trend == 'BEARISH' else 'CHOCH', bias='BEARISH',
                    level=state.swing_low.level, time=current_candle.at))
                state.trend = 'BEARISH'
                if len(state.structures) > 10:
                    state.structures.pop(0)

    def process_candle(self, symbol: str, candle: Candle):
        """Process a new candle for SMC analysis"""
        with self.lock:
            if symbol not in self.states:
                return

            state = self.states[symbol]
            if state.candles and candle.at <= state.candles[-1].at:
                # Already holds this bar (or a later one) - e.g. a late start merged the official copy of the
                # bar in progress at the start before its live copy was flushed. Keep the official one; a
                # second copy with the same time would corrupt swing and structure detection.
                return

            # A new session starts: the session just ended becomes part of the RVOL baseline (it is still
            # whole in the buffer here; later trims would cut into it).
            if state.candles and candle.at.date() != state.candles[-1].at.date():
                self._remember_volumes(state, state.candles)

            # Add candle to history
            state.candles.append(candle)
            state.live_hi = state.live_lo = None         # ticks after this candle start a new live extreme
            state.live_session_date = candle.at.date()   # date of the latest LIVE candle (seeds never set it)
            if len(state.candles) > self.max_candles:
                dropped = state.candles.pop(0)
                anchor = getattr(state, 'structure_anchor', None)
                if anchor is not None and (anchor.last_at is None or dropped.at > anchor.last_at):
                    anchor.update(dropped)          # the anchor = structure state just before the buffer

            # Update trailing extremes with new candle
            if not state.trailing_high or candle.high > state.trailing_high:
                state.trailing_high = candle.high
                state.trailing_high_time = candle.at

            if not state.trailing_low or candle.low < state.trailing_low:
                state.trailing_low = candle.low
                state.trailing_low_time = candle.at

            # Perform full analysis
            self._analyze_symbol(state)

    @staticmethod
    def _absorb_unbarred(st, at, extra) -> None:
        """An official bar at `at` holds `extra` more volume than its live copy. When `at` is next to a feed outage
        - the bar the outage started in (the last bar held before the entry) or the first bar after it (the entry's
        own bar) - that extra is outage volume already booked in the first unbarred entry at or after `at`: take
        it out (never below 0). Otherwise it is a genuine correction of the live bar and no entry is touched.
        Returns the extra that found no entry yet (the outage may still be running: `add_unbarred_volume` takes
        it out of the entry when it is booked)."""
        unb = getattr(st, 'unbarred', None)
        if not extra or extra <= 0:
            return 0
        if not unb:
            return extra
        later = sorted((t for t, _ in unb if t >= at))
        if not later:
            return extra
        e_at = later[0]
        if any(at < c.at < e_at for c in st.candles):
            return 0                     # not the bar next to the outage: a real correction
        out = []
        for t, v in unb:
            if t == e_at and extra > 0:
                take = min(v, extra)
                v, extra = v - take, extra - take
            if v > 0:
                out.append((t, v))
        st.unbarred = out
        return 0

    def reconcile_official(self, symbol: str, bars: list[Candle]) -> int:
        """Replace live-built candles with the exchange's OFFICIAL copy of the same bar (audit S-B8: the SMC
        engine only ever saw the websocket-built bars; ORB's REST reconciliation never reached it). A bar
        whose official OHLCV differs replaces the live one and the buffer is re-analysed in time order
        (load_historical_candles: the structure state continues from its anchor, so a correction re-runs the
        buffer, never the history). Bars SMC does not hold are ignored (a late start has its own merge).
        Returns the number of bars corrected."""
        with self.lock:
            st = self.states.get(symbol)
            if st is None or not st.candles or not bars:
                return 0
            pos = {int(c.at.timestamp()): i for i, c in enumerate(st.candles)}
            fixed = 0
            for b in bars:
                i = pos.get(int(b.at.timestamp()))
                if i is None:
                    continue
                c = st.candles[i]
                if (c.open, c.high, c.low, c.close, c.volume) != (b.open, b.high, b.low, b.close, b.volume):
                    st.candles[i] = Candle(at=c.at, open=b.open, high=b.high, low=b.low, close=b.close,
                                           volume=b.volume)
                    fixed += 1
                    # A feed outage's volume is booked as ONE unbarred entry at the first bar after the gap
                    # (add_unbarred_volume): the TAIL of the bar the outage started in, the bars it covered and the
                    # HEAD of the bar after it. The official copy of either neighbouring bar holds part of that volume
                    # already: move its extra out of the entry so the day's total is not counted twice.
                    left = self._absorb_unbarred(st, c.at, (b.volume or 0) - (c.volume or 0))
                    if left > 0:      # not (yet) matched by an outage entry: remembered for one booked later
                        st.official_extra[c.at] = (st.official_extra.get(c.at, 0) or 0) + left
            if fixed:
                self.load_historical_candles(symbol, list(st.candles))
            return fixed

    def process_tick(self, symbol: str, tick: Tick):
        """Update current price from tick data"""
        with self.lock:
            if symbol not in self.states:
                return

            state = self.states[symbol]
            state.last_tick = tick
            # the in-progress bar's extremes (ticks since the latest candle): the dealing range extends with
            # them before the bar closes, as LuxAlgo's trailing extremes do on the realtime bar
            day = getattr(tick.time, 'date', lambda: None)() if tick.time else None
            if state.live_hi is None or state.live_day != day:
                state.live_hi = state.live_lo = tick.price
                state.live_day = day
            else:
                state.live_hi = max(state.live_hi, tick.price)
                state.live_lo = min(state.live_lo, tick.price)

            # Update opportunity only if we have enough candles for proper analysis
            # Need 101+ candles to have detected pivots
            if len(state.candles) >= 101:
                self._update_opportunity(state, tick.price)

    def _update_opportunity(self, state: SMCSymbolState, current_price: float):
        """Calculate and update SMC opportunity for a symbol"""
        if not state.trailing_high or not state.trailing_low:
            return

        _zhi, _zlo = zone_range(state, current_price)
        zones = calculate_zones(_zhi, _zlo) if _zhi is not None and _zlo is not None else []
        current_zone = get_current_zone(current_price, zones)

        # Track zone changes for recency scoring
        if current_zone:
            zone_type = current_zone.zone_type
            if state.current_zone_type != zone_type:
                # Zone changed - record entry time, on the CANDLE clock: the score ages it against the
                # latest candle's time, so stamping it with the wall clock mixed two clocks (a replay then
                # always saw a "just entered" zone, and live never did).
                state.current_zone_type = zone_type
                if incremental_structure_on(self.config):
                    state.zone_entry_time = state.candles[-1].at if state.candles else now_ist()
                else:
                    state.zone_entry_time = now_ist()

        # Order-block freshness before scoring.
        if state.order_blocks:
            if luxalgo_ob_freshness_on(self.config):
                # LuxAlgo's rule ONLY: a block is dead once price trades through its FAR edge (bullish:
                # below its low; bearish: above its high). The candles already applied that at each close
                # (structure state); a tick through the far edge kills it now rather than at the close.
                # The legacy pass (any of the last 20 candles reaching the block's body, the block's own
                # candle included) is NOT run on top: it made every block younger than 20 bars "used" and
                # blocks price had traded through "fresh" again 20 bars later.
                for ob in state.order_blocks:
                    if not ob.mitigated and ((ob.bias == 'BULLISH' and current_price < ob.low) or
                                             (ob.bias == 'BEARISH' and current_price > ob.high)):
                        ob.mitigated = True
            else:
                update_order_block_mitigation(state.order_blocks, current_price, state.candles)

        score = calculate_smc_score(state, current_price)

        # Filter out low-score opportunities
        # Lower threshold (35) to avoid filtering good setups during non-market hours
        if score < 35:
            state.opportunity = None
            return

        # Create opportunity
        _kh, _kl = key_levels(state)
        state.opportunity = SMCOpportunity(
            symbol=state.info.symbol,
            price=current_price,
            score=score,
            zone=current_zone,
            strong_high=_kh.level if _kh and _kh.is_strong else None,
            strong_low=_kl.level if _kl and _kl.is_strong else None,
            weak_high=_kh.level if _kh and not _kh.is_strong else None,
            weak_low=_kl.level if _kl and not _kl.is_strong else None,
            bullish_order_blocks=[ob for ob in state.order_blocks if ob.bias == 'BULLISH'][-3:],
            bearish_order_blocks=[ob for ob in state.order_blocks if ob.bias == 'BEARISH'][-3:],
            # the LATEST break by candle time (`latest_break`, swing wins a tie, under smc_incremental_structure)
            recent_structure=(latest_break(state) if state.latest_break_by_time
                              else max(state.structures, key=lambda x: x.time) if state.structures else None),
            time=now_ist(),
            note=self._generate_note(state, current_zone)
        )
        # Derived auto-trade plan (long in discount / short in premium, only inside a fresh order
        # block). None/not-in-OB setups are simply not auto-traded; the order engine reads this.
        state.opportunity.trade = derive_smc_trade_plan(
            state, current_zone, current_price, self.config)
        # Structure data for the owner's "break in my direction, then the pullback" rule (data only; the
        # order engine keeps reading `structure_break` = recent_structure until the rule's wording is fixed).
        try:
            gd = structure_gate_data(state, (state.opportunity.trade or {}).get('side'),
                                     str(self.config.get('smc_break_from') or '09:30'),
                                     cancel_by='any' if incremental_structure_on(self.config) else 'swing')
            state.opportunity.swing_break = gd['swing_break']
            state.opportunity.internal_break = gd['internal_break']
            state.opportunity.aligned_break_today = gd['aligned_break_today']
        except Exception:
            pass
        # Decision-support confluence stack for the radar (context for the trader; never an auto gate).
        try:
            from . import confluence_stack
            from .rvol import RvolConfig
            side = (state.opportunity.trade or {}).get('side')
            state.opportunity.confluence = confluence_stack.compute_confluence_stack(
                # SMC uses CUMULATIVE RVOL (day accumulation/distribution) — config `smc_rvol_mode`,
                # independent of ORB's per-bar mode; falls back to the shared `rvol_mode`.
                state, side, rvol_cfg=RvolConfig.from_config(self.config, mode=self.config.get('smc_rvol_mode')),
                # The session as the engine knows it (session_clock above): yesterday's bars are never shown as
                # "today", and today's bars seeded after a mid-session restart are.
                session_date=self._confluence_session_date(state), config=self.config)
        except Exception:
            state.opportunity.confluence = None

    def _generate_note(self, state: SMCSymbolState, zone: Optional[SMCZone]) -> str:
        """Generate descriptive note for the opportunity"""
        if not zone:
            return ""

        notes = []
        kh, kl = key_levels(state)

        if zone.zone_type == 'PREMIUM':
            notes.append("In premium zone")
            if kh and kh.is_strong:
                notes.append("near strong high - potential reversal")
            elif kh:
                notes.append("near weak high")
        elif zone.zone_type == 'DISCOUNT':
            notes.append("In discount zone")
            if kl and kl.is_strong:
                notes.append("near strong low - potential reversal")
            elif kl:
                notes.append("near weak low")
        else:
            notes.append("In equilibrium zone")

        if state.order_blocks:
            recent_ob = state.order_blocks[-1]
            notes.append(f"{recent_ob.bias.lower()} order block nearby")

        if state.structures:
            recent_structure = _score_break(state)
            notes.append(f"{recent_structure.bias.lower()} {recent_structure.structure_type}")

        return " · ".join(notes)

    def get_opportunities(self) -> list[SMCOpportunity]:
        """Get all current SMC opportunities sorted by score"""
        with self.lock:
            opportunities = []
            for state in self.states.values():
                if state.opportunity and state.opportunity.score >= 35:
                    opportunities.append(state.opportunity)

            # Sort by score descending
            opportunities.sort(key=lambda x: x.score, reverse=True)
            return opportunities

    def debug_scores(self) -> dict:
        """Read-only visibility into WHY the SMC radar is (or isn't) firing: every symbol's live zone
        and score WITHOUT the >=35 opportunity filter, plus a summary. Explains an empty radar at a
        glance (e.g. 'max score 28; 94/100 in EQUILIBRIUM' -> no premium/discount extreme to fade).
        Never mutates engine state — it reuses the same zone/score math get_opportunities relies on,
        but skips the order-block mitigation refresh (so scores can trail the live value by at most one
        tick; good enough for a diagnostic)."""
        from collections import Counter
        with self.lock:
            rows = []
            for symbol, state in self.states.items():
                n = len(state.candles)
                price = state.last_tick.price if state.last_tick else None
                zone = score = None
                if n >= 101 and price and state.trailing_high and state.trailing_low:
                    zhi, zlo = zone_range(state, price)
                    if zhi and zlo and zhi > zlo:
                        zc = get_current_zone(price, calculate_zones(zhi, zlo))
                        zone = zc.zone_type if zc else None
                    score = calculate_smc_score(state, price)
                rows.append({
                    'symbol': symbol, 'price': price, 'zone': zone, 'score': score,
                    'candles': n, 'order_blocks': len(state.order_blocks),
                    'fresh_order_blocks': sum(1 for ob in state.order_blocks if not ob.mitigated),
                })
            scored = [r for r in rows if r['score'] is not None]
            return {
                'symbols': len(rows),
                'scored': len(scored),
                'warming': sum(1 for r in rows if r['candles'] < 101),
                'opportunity_threshold': 35,
                'max_score': max((r['score'] for r in scored), default=None),
                'at_or_above_threshold': sum(1 for r in scored if r['score'] >= 35),
                'near_miss_20_to_34': sum(1 for r in scored if 20 <= r['score'] < 35),
                'zone_distribution': dict(Counter(r['zone'] for r in scored)),
                'rows': sorted(rows, key=lambda r: (r['score'] if r['score'] is not None else -1),
                               reverse=True),
            }

    def get_state(self, symbol: str) -> Optional[SMCSymbolState]:
        """Get SMC state for a specific symbol"""
        with self.lock:
            return self.states.get(symbol)
