"""Smart Money Concepts (SMC) engine for identifying institutional trading opportunities.

Implements structure detection, order blocks, premium/discount zones based on SMC methodology.
Enhanced with institutional-grade OB and FVG detection.
"""
from __future__ import annotations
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


def zone_range(state) -> tuple[Optional[float], Optional[float]]:
    """The active premium/discount range — the current 'swing leg'.

    LuxAlgo-style: premium/discount are measured against the dealing range defined by the latest
    **swing high and swing low** (the strong/weak structure), NOT the absolute trailing extremes —
    which can freeze on a stale multi-day wick and make our zones disagree with the trader's chart.
    Falls back to internal (faster) pivots, then to the trailing extremes, and guards against an
    inverted range (swing low above swing high after a cross).
    """
    hi = lo = None
    if state.swing_high and state.swing_low:
        hi, lo = state.swing_high.level, state.swing_low.level
    if (hi is None or lo is None or hi <= lo) and state.internal_high and state.internal_low:
        hi, lo = state.internal_high.level, state.internal_low.level
    if hi is None or lo is None or hi <= lo:
        hi, lo = state.trailing_high, state.trailing_low
    return hi, lo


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
    if bool(config.get('smc_sweep_entry', False)):
        cs = getattr(state, 'candles', None) or []
        if cs:
            c = cs[-1]
            if side == 'LONG':
                pool = [l for l in (getattr(state, 'equal_lows', None) or []) if l < current_price]
                if state.swing_low and state.swing_low.level < current_price:
                    pool.append(state.swing_low.level)
                in_sweep = any(c.low < lvl <= c.close for lvl in pool)
            else:
                pool = [h for h in (getattr(state, 'equal_highs', None) or []) if h > current_price]
                if state.swing_high and state.swing_high.level > current_price:
                    pool.append(state.swing_high.level)
                in_sweep = any(c.high > lvl >= c.close for lvl in pool)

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
    if side == 'LONG':
        if in_fresh_ob:
            stop = ob.low - buf
        elif stop_mode == 'structure' and swing_lo is not None and swing_lo < current_price:
            stop = swing_lo - buf
        else:
            stop = current_price - atr_stop_dist
        if floor_dist > 0:
            stop = min(stop, current_price - floor_dist)   # push the stop at least floor_dist below entry
        if bool(config.get('smc_stop_beyond_liquidity', False)):
            # Place the stop BEYOND the sell-side liquidity pool (equal-lows / swing-low — where the crowd's
            # stops cluster) so a liquidity SWEEP that spikes through it and reverses doesn't stop us out
            # (the ABB case). Only ever widens the stop.
            pool = [l for l in (getattr(state, 'equal_lows', None) or []) if l < current_price]
            if swing_lo is not None and swing_lo < current_price:
                pool.append(swing_lo)
            if pool:
                stop = min(stop, min(pool) - buf)
        # Target = the nearest equal-high liquidity or swing high above; the range extreme if none.
        tc = [l for l in (getattr(state, 'equal_highs', None) or []) if l > current_price]
        if state.swing_high and state.swing_high.level > current_price:
            tc.append(state.swing_high.level)
        target = min(tc) if tc else state.trailing_high
    else:  # SHORT
        if in_fresh_ob:
            stop = ob.high + buf
        elif stop_mode == 'structure' and swing_hi is not None and swing_hi > current_price:
            stop = swing_hi + buf
        else:
            stop = current_price + atr_stop_dist
        if floor_dist > 0:
            stop = max(stop, current_price + floor_dist)   # push the stop at least floor_dist above entry
        if bool(config.get('smc_stop_beyond_liquidity', False)):
            # Stop BEYOND the buy-side liquidity pool (equal-highs / swing-high) so a sweep that spikes
            # through it and reverses doesn't stop the short out. Only ever widens the stop.
            pool = [l for l in (getattr(state, 'equal_highs', None) or []) if l > current_price]
            if swing_hi is not None and swing_hi > current_price:
                pool.append(swing_hi)
            if pool:
                stop = max(stop, max(pool) + buf)
        # Mirror for a SHORT: nearest equal-low liquidity or swing low below; the range extreme if none.
        tc = [l for l in (getattr(state, 'equal_lows', None) or []) if l < current_price]
        if state.swing_low and state.swing_low.level < current_price:
            tc.append(state.swing_low.level)
        target = max(tc) if tc else state.trailing_low

    plan = {'side': side, 'in_fresh_ob': in_fresh_ob, 'in_sweep': in_sweep}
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
    })
    # Whether the trade is with a STRONG swing level (short into a strong high / long off a strong low).
    # Shown on the radar as information; it is not a gate.
    plan['strong_level'] = bool(
        (side == 'SHORT' and state.swing_high and getattr(state.swing_high, 'is_strong', False))
        or (side == 'LONG' and state.swing_low and getattr(state.swing_low, 'is_strong', False)))
    if level_engine.enabled(config):
        plan['confluence'] = True   # a priced OB-tap / sweep plan is tradeable (key kept for the consumers)
    return plan


def calculate_smc_score(state: SMCSymbolState, current_price: float) -> int:
    """Calculate SMC opportunity score (0-100) based on confluence factors.

    Enhanced scoring system with 6 components (0-115 total, capped at 100):

    1. ZONE PROXIMITY (0-35 points):
       - Premium/Discount depth: 25-35 points (deeper = higher)
       - Equilibrium: 15 points (neutral zone, lower score)

    2. KEY LEVEL PROXIMITY (0-30 points):
       - Within 0.5% of strong high/low: 30/20 points
       - Within 1% of strong high/low: 25/15 points
       - Within 2% of strong high/low: 20/10 points
       - Further away: 10/5 points

    3. ORDER BLOCK CONFLUENCE (0-20 points) ⭐ ENHANCED:
       - Fresh OB (not mitigated):
         * IN 50% body zone + strong (>0.7): 20 points
         * IN 50% body zone + decent (>0.5): 15 points
         * IN 50% body zone + weak: 10 points
         * IN full OB range: 5-10 points
         * NEAR OB (<0.5%): 8 * strength
       - Mitigated OBs: 0 points (ignored)

    3B. FAIR VALUE GAP CONFLUENCE (0-15 points) ⭐ NEW:
       - Unfilled FVG:
         * IN large gap (>1%): 15 points
         * IN medium gap (>0.5%): 10 points
         * IN small gap: 5 points
         * NEAR gap (<0.5%): 5-8 points
       - Filled FVGs (>80%): 0 points (ignored)

    4. STRUCTURE ALIGNMENT (0-10 points):
       - Structure matches zone bias: 10 points
       - Structure present but misaligned: 5 points

    5. RECENCY FACTOR (-5 to +15 points):
       Pivot age (market-hours aware):
         - < 2 hours: +10 points
         - < 6 hours: +7 points
         - < 1 day: +5 points
         - < 2 days: +3 points
         - < 5 days: 0 points (neutral)
         - > 5 days: -5 points (penalty)
       Zone entry age:
         - < 15 minutes: +5 points
         - < 30 minutes: +3 points
         - < 60 minutes: +1 point

    This creates meaningful differentiation:
    - Premium + Strong High + Fresh OB + FVG: 95-100 (perfect setup)
    - Discount + Strong Low + Fresh OB + FVG: 95-100 (perfect setup)
    - Premium + Weak High + Aligned OB: 70-85 (good setup)
    - Discount + Mitigated OB (ignored): 35-55 (correctly lower)
    - Equilibrium setups: 40-60 (marginal)
    - Old setups get penalized progressively
    """
    if not state.trailing_high or not state.trailing_low:
        return 0

    _zhi, _zlo = zone_range(state)
    zones = calculate_zones(_zhi, _zlo)
    current_zone = get_current_zone(current_price, zones)

    if not current_zone:
        return 0

    score = 0
    range_size = state.trailing_high - state.trailing_low

    # === 1. ZONE PROXIMITY SCORING (0-35 points) ===
    # How deep into the premium/discount zone?
    _zone_span = (current_zone.high - current_zone.low) or 1e-9   # guard: zero-width zone
    if current_zone.zone_type == 'PREMIUM':
        # Higher score when deeper into premium (closer to top)
        zone_depth = (current_price - current_zone.low) / _zone_span
        score += int(25 + (zone_depth * 10))  # 25-35 points

    elif current_zone.zone_type == 'DISCOUNT':
        # Higher score when deeper into discount (closer to bottom)
        zone_depth = (current_zone.high - current_price) / _zone_span
        score += int(25 + (zone_depth * 10))  # 25-35 points

    else:  # EQUILIBRIUM
        # Lower base score for equilibrium
        score += 15  # 15 points

    # === 2. KEY LEVEL PROXIMITY (0-30 points) ===
    # Closer to strong/weak highs/lows = higher score
    proximity_bonus = 0

    if current_zone.zone_type == 'PREMIUM' and state.swing_high:
        # Distance to swing high (bearish setup)
        distance_pct = abs(current_price - state.swing_high.level) / state.swing_high.level

        if distance_pct < 0.005:  # Within 0.5%
            proximity_bonus = 30 if state.swing_high.is_strong else 20
        elif distance_pct < 0.01:  # Within 1%
            proximity_bonus = 25 if state.swing_high.is_strong else 15
        elif distance_pct < 0.02:  # Within 2%
            proximity_bonus = 20 if state.swing_high.is_strong else 10
        else:  # >2% away: a distant level shouldn't inflate the score (fix 2026-11-23)
            proximity_bonus = 5 if state.swing_high.is_strong else 2

    elif current_zone.zone_type == 'DISCOUNT' and state.swing_low:
        # Distance to swing low (bullish setup)
        distance_pct = abs(current_price - state.swing_low.level) / state.swing_low.level

        if distance_pct < 0.005:  # Within 0.5%
            proximity_bonus = 30 if state.swing_low.is_strong else 20
        elif distance_pct < 0.01:  # Within 1%
            proximity_bonus = 25 if state.swing_low.is_strong else 15
        elif distance_pct < 0.02:  # Within 2%
            proximity_bonus = 20 if state.swing_low.is_strong else 10
        else:  # >2% away: a distant level shouldn't inflate the score (fix 2026-11-23)
            proximity_bonus = 5 if state.swing_low.is_strong else 2

    score += proximity_bonus

    # === 3. ORDER BLOCK CONFLUENCE (0-20 points) ===
    # Enhanced: Uses mitigation status, strength, and 50% body zones
    ob_bonus = 0.0
    for ob in state.order_blocks[-5:]:  # Check last 5 order blocks
        # Skip mitigated OBs (they've been touched and are less valuable)
        if ob.mitigated:
            continue

        cand = 0.0
        # Check if price is within the enhanced body zone (50% retracement)
        in_body_zone = (ob.body_low is not None and ob.body_high is not None
                        and ob.body_low <= current_price <= ob.body_high)

        if in_body_zone:
            # Price IS in the key institutional zone (50% body)
            base_score = 20 if ob.strength > 0.7 else (15 if ob.strength > 0.5 else 10)
            # Apply zone alignment multiplier
            if current_zone.zone_type == 'PREMIUM' and ob.bias == 'BEARISH':
                cand = base_score  # Perfect alignment
            elif current_zone.zone_type == 'DISCOUNT' and ob.bias == 'BULLISH':
                cand = base_score  # Perfect alignment
            else:
                cand = base_score * 0.5  # Some confluence but not aligned

        # Check if price is within the full OB range (but not body zone)
        elif ob.low <= current_price <= ob.high:
            # In OB but not at optimal 50% zone
            cand = 10 if ob.strength > 0.6 else 5

        # Check if price is near the OB (within 0.5%)
        elif ob.low > 0 and current_price > 0:
            distance_pct = min(abs(current_price - ob.low) / current_price,
                               abs(current_price - ob.high) / current_price)
            if distance_pct < 0.005:  # Within 0.5%
                cand = 8 * ob.strength

        # Credit only the STRONGEST qualifying OB, not the first one found (fix 2026-11-23).
        ob_bonus = max(ob_bonus, cand)

    score += min(ob_bonus, 20)  # Cap at 20 points

    # === 3B. FAIR VALUE GAP CONFLUENCE (0-15 points) ===
    # Scores unfilled FVGs (institutional price imbalances). Credit the STRONGEST qualifying FVG, not
    # the first one found (audit fix B, 2026-12-02 — mirrors the order-block max() fix).
    fvg_bonus = 0.0
    if getattr(state, 'fair_value_gaps', None):
        for fvg in state.fair_value_gaps[-10:]:  # Check last 10 FVGs
            if fvg.filled:                        # skip filled FVGs (no longer valid)
                continue
            cand = 0.0
            if fvg.low <= current_price <= fvg.high:
                # Price IS in the unfilled gap
                base_score = 15 if fvg.gap_size_pct > 1.0 else (10 if fvg.gap_size_pct > 0.5 else 5)
                if current_zone.zone_type == 'PREMIUM' and fvg.bias == 'BEARISH':
                    cand = base_score
                elif current_zone.zone_type == 'DISCOUNT' and fvg.bias == 'BULLISH':
                    cand = base_score
                else:
                    cand = base_score * 0.6       # some value but not aligned
            elif fvg.low > 0:
                distance_pct = min(abs(current_price - fvg.low) / current_price,
                                   abs(current_price - fvg.high) / current_price)
                if distance_pct < 0.005:          # within 0.5%
                    cand = 8 if fvg.gap_size_pct > 0.5 else 5
            fvg_bonus = max(fvg_bonus, cand)

    score += min(fvg_bonus, 15)  # Cap at 15 points

    # === 3C. EQUAL HIGHS / LOWS — LIQUIDITY TARGET (0-10 points) ===
    # Liquidity resting beyond the setup is what price is drawn to: equal HIGHS above a discount/long
    # (a pool to sweep), equal LOWS below a premium/short. Nearer liquidity scores higher.
    eq_bonus = 0
    if current_zone.zone_type == 'DISCOUNT' and getattr(state, 'equal_highs', None):
        above = [lvl for lvl in state.equal_highs if lvl > current_price]
        if above:
            dist = (min(above) - current_price) / current_price
            eq_bonus = 10 if dist < 0.01 else (7 if dist < 0.02 else 4)
    elif current_zone.zone_type == 'PREMIUM' and getattr(state, 'equal_lows', None):
        below = [lvl for lvl in state.equal_lows if lvl < current_price]
        if below:
            dist = (current_price - max(below)) / current_price
            eq_bonus = 10 if dist < 0.01 else (7 if dist < 0.02 else 4)
    score += min(eq_bonus, 10)

    # === 4. STRUCTURE ALIGNMENT (0-10 points) ===
    if state.structures:
        recent_structure = state.structures[-1]
        if current_zone.zone_type == 'PREMIUM' and recent_structure.bias == 'BEARISH':
            score += 10  # Bearish structure in premium
        elif current_zone.zone_type == 'DISCOUNT' and recent_structure.bias == 'BULLISH':
            score += 10  # Bullish structure in discount
        elif recent_structure.bias == 'BEARISH' or recent_structure.bias == 'BULLISH':
            score += 5  # Some structure present

    # === 5. RECENCY FACTOR (0-15 points bonus/penalty) ===
    # Recent pivots and zone entries are more valuable. Audit fix A (2026-12-02): age against the LATEST
    # CANDLE time, not the wall clock — otherwise replaying a captured session (the v2 fidelity gate /
    # any backtest) ages everything against real-now and scores recency wrong.
    now = state.candles[-1].at if getattr(state, 'candles', None) else now_ist()
    recency_bonus = 0

    # Check pivot recency (how recently the pivot was formed)
    # Use lenient thresholds to avoid filtering good setups during non-market hours
    if current_zone.zone_type == 'PREMIUM' and state.swing_high:
        pivot_age_hours = (now - state.swing_high.time).total_seconds() / 3600  # hours
        pivot_age_days = pivot_age_hours / 24  # days

        if pivot_age_hours < 2:  # Last 2 hours - very fresh
            recency_bonus += 10
        elif pivot_age_hours < 6:  # Last 6 hours - fresh
            recency_bonus += 7
        elif pivot_age_days < 1:  # Same calendar day - recent
            recency_bonus += 5
        elif pivot_age_days < 2:  # Yesterday - still relevant
            recency_bonus += 3
        elif pivot_age_days < 5:  # Last few days - aging but OK
            recency_bonus += 0  # neutral, don't penalize
        else:
            recency_bonus -= 5  # Multiple days old - penalize

    elif current_zone.zone_type == 'DISCOUNT' and state.swing_low:
        pivot_age_hours = (now - state.swing_low.time).total_seconds() / 3600  # hours
        pivot_age_days = pivot_age_hours / 24  # days

        if pivot_age_hours < 2:  # Last 2 hours - very fresh
            recency_bonus += 10
        elif pivot_age_hours < 6:  # Last 6 hours - fresh
            recency_bonus += 7
        elif pivot_age_days < 1:  # Same calendar day - recent
            recency_bonus += 5
        elif pivot_age_days < 2:  # Yesterday - still relevant
            recency_bonus += 3
        elif pivot_age_days < 5:  # Last few days - aging but OK
            recency_bonus += 0  # neutral, don't penalize
        else:
            recency_bonus -= 5  # Multiple days old - penalize

    # Check when price entered the current zone (MORE IMPORTANT)
    if state.zone_entry_time:
        zone_entry_age = (now - state.zone_entry_time).total_seconds() / 60  # minutes
        if zone_entry_age < 15:  # Last 15 minutes - VERY fresh setup
            recency_bonus += 5
        elif zone_entry_age < 30:  # Last 30 minutes - fresh
            recency_bonus += 3
        elif zone_entry_age < 60:  # Last hour - recent
            recency_bonus += 1
        # No penalty for older zone entries - just no bonus

    score += recency_bonus

    # === FINAL SCORE ===
    # Ensure score is between 0-100
    final_score = max(0, min(score, 100))

    return final_score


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


def calculate_smc_score_with_breakdown(state: SMCSymbolState, current_price: float) -> Tuple[int, Dict[str, any]]:
    """Calculate SMC score and return detailed breakdown of each component.

    Returns:
        Tuple of (final_score: int, breakdown: dict)

    Breakdown contains:
        - zone_score: 0-35 pts
        - key_level_score: 0-30 pts
        - order_block_score: 0-20 pts
        - fvg_score: 0-15 pts
        - structure_score: 0-10 pts
        - recency_score: -5 to +15 pts
        - raw_total: Sum before capping
        - final_score: 0-100 (capped)
        - details: Additional context for each component
    """
    if not state.trailing_high or not state.trailing_low:
        return 0, {
            'zone_score': 0,
            'key_level_score': 0,
            'order_block_score': 0,
            'fvg_score': 0,
            'structure_score': 0,
            'recency_score': 0,
            'raw_total': 0,
            'final_score': 0,
            'details': {'error': 'No trailing high/low available'}
        }

    _zhi, _zlo = zone_range(state)
    zones = calculate_zones(_zhi, _zlo)
    current_zone = get_current_zone(current_price, zones)

    if not current_zone:
        return 0, {
            'zone_score': 0,
            'key_level_score': 0,
            'order_block_score': 0,
            'fvg_score': 0,
            'structure_score': 0,
            'recency_score': 0,
            'raw_total': 0,
            'final_score': 0,
            'details': {'error': 'Price not in any zone'}
        }

    breakdown = {
        'zone_score': 0,
        'key_level_score': 0,
        'order_block_score': 0,
        'fvg_score': 0,
        'structure_score': 0,
        'recency_score': 0,
        'details': {}
    }

    range_size = state.trailing_high - state.trailing_low

    # === 1. ZONE PROXIMITY ===
    if current_zone.zone_type == 'PREMIUM':
        zone_depth = (current_price - current_zone.low) / (current_zone.high - current_zone.low)
        breakdown['zone_score'] = int(25 + (zone_depth * 10))
        breakdown['details']['zone'] = f"Premium (depth: {zone_depth:.1%})"
    elif current_zone.zone_type == 'DISCOUNT':
        zone_depth = (current_zone.high - current_price) / (current_zone.high - current_zone.low)
        breakdown['zone_score'] = int(25 + (zone_depth * 10))
        breakdown['details']['zone'] = f"Discount (depth: {zone_depth:.1%})"
    else:
        breakdown['zone_score'] = 15
        breakdown['details']['zone'] = "Equilibrium"

    # === 2. KEY LEVEL PROXIMITY ===
    proximity_bonus = 0
    if current_zone.zone_type == 'PREMIUM' and state.swing_high:
        distance_pct = abs(current_price - state.swing_high.level) / state.swing_high.level
        if distance_pct < 0.005:
            proximity_bonus = 30 if state.swing_high.is_strong else 20
        elif distance_pct < 0.01:
            proximity_bonus = 25 if state.swing_high.is_strong else 15
        elif distance_pct < 0.02:
            proximity_bonus = 20 if state.swing_high.is_strong else 10
        else:
            proximity_bonus = 10 if state.swing_high.is_strong else 5

        breakdown['details']['key_level'] = f"{'Strong' if state.swing_high.is_strong else 'Weak'} High ({distance_pct:.2%} away)"

    elif current_zone.zone_type == 'DISCOUNT' and state.swing_low:
        distance_pct = abs(current_price - state.swing_low.level) / state.swing_low.level
        if distance_pct < 0.005:
            proximity_bonus = 30 if state.swing_low.is_strong else 20
        elif distance_pct < 0.01:
            proximity_bonus = 25 if state.swing_low.is_strong else 15
        elif distance_pct < 0.02:
            proximity_bonus = 20 if state.swing_low.is_strong else 10
        else:
            proximity_bonus = 10 if state.swing_low.is_strong else 5

        breakdown['details']['key_level'] = f"{'Strong' if state.swing_low.is_strong else 'Weak'} Low ({distance_pct:.2%} away)"
    else:
        breakdown['details']['key_level'] = "None"

    breakdown['key_level_score'] = proximity_bonus

    # === 3. ORDER BLOCK CONFLUENCE ===
    ob_bonus = 0
    ob_details = []
    for ob in state.order_blocks[-5:]:
        if ob.mitigated:
            continue

        in_body_zone = False
        if ob.body_low is not None and ob.body_high is not None:
            in_body_zone = ob.body_low <= current_price <= ob.body_high

        if in_body_zone:
            base_score = 20 if ob.strength > 0.7 else (15 if ob.strength > 0.5 else 10)
            if current_zone.zone_type == 'PREMIUM' and ob.bias == 'BEARISH':
                ob_bonus += base_score
                ob_details.append(f"In {ob.bias} OB (strength: {ob.strength:.1f}, aligned)")
            elif current_zone.zone_type == 'DISCOUNT' and ob.bias == 'BULLISH':
                ob_bonus += base_score
                ob_details.append(f"In {ob.bias} OB (strength: {ob.strength:.1f}, aligned)")
            else:
                ob_bonus += base_score * 0.5
                ob_details.append(f"In {ob.bias} OB (strength: {ob.strength:.1f}, not aligned)")
        elif ob.low <= current_price <= ob.high:
            base_score = 10 if ob.strength > 0.6 else 5
            ob_bonus += base_score
            ob_details.append(f"In {ob.bias} OB range (strength: {ob.strength:.1f})")
        elif ob.low > 0:
            distance_pct = min(abs(current_price - ob.low) / current_price,
                             abs(current_price - ob.high) / current_price)
            if distance_pct < 0.005:
                ob_bonus += 8 * ob.strength
                ob_details.append(f"Near {ob.bias} OB ({distance_pct:.2%})")

        if ob_bonus > 0:
            break

    breakdown['order_block_score'] = min(ob_bonus, 20)
    breakdown['details']['order_blocks'] = ob_details[0] if ob_details else "None fresh/aligned"

    # === 3B. FAIR VALUE GAP === (audit fix B: credit the STRONGEST qualifying FVG, not the first)
    fvg_bonus = 0.0
    fvg_detail = None
    if getattr(state, 'fair_value_gaps', None):
        for fvg in state.fair_value_gaps[-10:]:
            if fvg.filled:
                continue
            cand, detail = 0.0, None
            if fvg.low <= current_price <= fvg.high:
                base_score = 15 if fvg.gap_size_pct > 1.0 else (10 if fvg.gap_size_pct > 0.5 else 5)
                if current_zone.zone_type == 'PREMIUM' and fvg.bias == 'BEARISH':
                    cand, detail = base_score, f"In {fvg.bias} FVG ({fvg.gap_size_pct:.2f}%, aligned)"
                elif current_zone.zone_type == 'DISCOUNT' and fvg.bias == 'BULLISH':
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

    breakdown['fvg_score'] = min(fvg_bonus, 15)
    breakdown['details']['fvg'] = fvg_detail or "None unfilled"

    # === 4. STRUCTURE ALIGNMENT ===
    structure_score = 0
    if state.structures:
        recent_structure = state.structures[-1]
        if current_zone.zone_type == 'PREMIUM' and recent_structure.bias == 'BEARISH':
            structure_score = 10
            breakdown['details']['structure'] = f"{recent_structure.bias} {recent_structure.structure_type} (aligned)"
        elif current_zone.zone_type == 'DISCOUNT' and recent_structure.bias == 'BULLISH':
            structure_score = 10
            breakdown['details']['structure'] = f"{recent_structure.bias} {recent_structure.structure_type} (aligned)"
        elif recent_structure.bias in ('BEARISH', 'BULLISH'):
            structure_score = 5
            breakdown['details']['structure'] = f"{recent_structure.bias} {recent_structure.structure_type}"
    else:
        breakdown['details']['structure'] = "None"

    breakdown['structure_score'] = structure_score

    # === 5. RECENCY FACTOR === (audit fix A: age against the latest candle, not the wall clock)
    from datetime import datetime
    now = state.candles[-1].at if getattr(state, 'candles', None) else now_ist()
    recency_bonus = 0
    recency_details = []

    if current_zone.zone_type == 'PREMIUM' and state.swing_high:
        pivot_age_hours = (now - state.swing_high.time).total_seconds() / 3600
        pivot_age_days = pivot_age_hours / 24

        if pivot_age_hours < 2:
            recency_bonus += 10
            recency_details.append(f"Pivot < 2hrs (+10)")
        elif pivot_age_hours < 6:
            recency_bonus += 7
            recency_details.append(f"Pivot < 6hrs (+7)")
        elif pivot_age_days < 1:
            recency_bonus += 5
            recency_details.append(f"Pivot < 1day (+5)")
        elif pivot_age_days < 2:
            recency_bonus += 3
            recency_details.append(f"Pivot < 2days (+3)")
        elif pivot_age_days < 5:
            recency_details.append(f"Pivot {pivot_age_days:.1f}days (0)")
        else:
            recency_bonus -= 5
            recency_details.append(f"Pivot old (-5)")

    elif current_zone.zone_type == 'DISCOUNT' and state.swing_low:
        pivot_age_hours = (now - state.swing_low.time).total_seconds() / 3600
        pivot_age_days = pivot_age_hours / 24

        if pivot_age_hours < 2:
            recency_bonus += 10
            recency_details.append(f"Pivot < 2hrs (+10)")
        elif pivot_age_hours < 6:
            recency_bonus += 7
            recency_details.append(f"Pivot < 6hrs (+7)")
        elif pivot_age_days < 1:
            recency_bonus += 5
            recency_details.append(f"Pivot < 1day (+5)")
        elif pivot_age_days < 2:
            recency_bonus += 3
            recency_details.append(f"Pivot < 2days (+3)")
        elif pivot_age_days < 5:
            recency_details.append(f"Pivot {pivot_age_days:.1f}days (0)")
        else:
            recency_bonus -= 5
            recency_details.append(f"Pivot old (-5)")

    if state.zone_entry_time:
        zone_entry_age = (now - state.zone_entry_time).total_seconds() / 60
        if zone_entry_age < 15:
            recency_bonus += 5
            recency_details.append(f"Zone entry < 15min (+5)")
        elif zone_entry_age < 30:
            recency_bonus += 3
            recency_details.append(f"Zone entry < 30min (+3)")
        elif zone_entry_age < 60:
            recency_bonus += 1
            recency_details.append(f"Zone entry < 1hr (+1)")

    breakdown['recency_score'] = recency_bonus
    breakdown['details']['recency'] = ", ".join(recency_details) if recency_details else "No bonus"

    # === FINAL ===
    raw_total = (breakdown['zone_score'] + breakdown['key_level_score'] +
                 breakdown['order_block_score'] + breakdown['fvg_score'] +
                 breakdown['structure_score'] + breakdown['recency_score'])

    final_score = max(0, min(raw_total, 100))

    breakdown['raw_total'] = raw_total
    breakdown['final_score'] = final_score

    return final_score, breakdown


class SMCEngine:
    """Engine for Smart Money Concepts analysis across multiple symbols"""

    def __init__(self, instruments: list[Instrument], config: dict):
        self.config = config
        self.lock = threading.RLock()
        self.states: dict[str, SMCSymbolState] = {
            info.symbol: SMCSymbolState(info=info)
            for info in instruments
        }
        # Keep more candles for proper swing detection (50 left + 50 right + buffer)
        self.max_candles = 150

    def load_historical_candles(self, symbol: str, candles: list[Candle]):
        """Pre-load historical candles for a symbol to enable proper swing detection"""
        with self.lock:
            if symbol not in self.states:
                return

            state = self.states[symbol]
            # Sort by time and keep most recent candles
            all_candles = sorted(candles, key=lambda c: c.at)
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

    def _analyze_symbol(self, state: SMCSymbolState):
        """Internal method to analyze a symbol's candles for SMC patterns"""
        if len(state.candles) < 101:  # Need 101 candles for proper swing detection (50+1+50)
            return

        # Update ATR
        state.atr = calculate_atr(state.candles)

        # Issue #6 faithful LuxAlgo detectors (default ON). Flag off → the legacy approximations.
        faithful = bool(self.config.get('smc_faithful_detectors', True))

        # Detect pivots — LuxAlgo leg method, or the legacy symmetric fractal.
        if faithful:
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
        if faithful:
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
        if faithful:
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

            # Add candle to history
            state.candles.append(candle)
            if len(state.candles) > self.max_candles:
                state.candles.pop(0)

            # Update trailing extremes with new candle
            if not state.trailing_high or candle.high > state.trailing_high:
                state.trailing_high = candle.high
                state.trailing_high_time = candle.at

            if not state.trailing_low or candle.low < state.trailing_low:
                state.trailing_low = candle.low
                state.trailing_low_time = candle.at

            # Perform full analysis
            self._analyze_symbol(state)

    def process_tick(self, symbol: str, tick: Tick):
        """Update current price from tick data"""
        with self.lock:
            if symbol not in self.states:
                return

            state = self.states[symbol]
            state.last_tick = tick

            # Update opportunity only if we have enough candles for proper analysis
            # Need 101+ candles to have detected pivots
            if len(state.candles) >= 101:
                self._update_opportunity(state, tick.price)

    def _update_opportunity(self, state: SMCSymbolState, current_price: float):
        """Calculate and update SMC opportunity for a symbol"""
        if not state.trailing_high or not state.trailing_low:
            return

        _zhi, _zlo = zone_range(state)
        zones = calculate_zones(_zhi, _zlo)
        current_zone = get_current_zone(current_price, zones)

        # Track zone changes for recency scoring
        if current_zone:
            zone_type = current_zone.zone_type
            if state.current_zone_type != zone_type:
                # Zone changed - record entry time
                state.current_zone_type = zone_type
                state.zone_entry_time = now_ist()

        # Update order block mitigation status before scoring
        if state.order_blocks:
            update_order_block_mitigation(state.order_blocks, current_price, state.candles)

        score = calculate_smc_score(state, current_price)

        # Filter out low-score opportunities
        # Lower threshold (35) to avoid filtering good setups during non-market hours
        if score < 35:
            state.opportunity = None
            return

        # Create opportunity
        state.opportunity = SMCOpportunity(
            symbol=state.info.symbol,
            price=current_price,
            score=score,
            zone=current_zone,
            strong_high=state.swing_high.level if state.swing_high and state.swing_high.is_strong else None,
            strong_low=state.swing_low.level if state.swing_low and state.swing_low.is_strong else None,
            weak_high=state.swing_high.level if state.swing_high and not state.swing_high.is_strong else None,
            weak_low=state.swing_low.level if state.swing_low and not state.swing_low.is_strong else None,
            bullish_order_blocks=[ob for ob in state.order_blocks if ob.bias == 'BULLISH'][-3:],
            bearish_order_blocks=[ob for ob in state.order_blocks if ob.bias == 'BEARISH'][-3:],
            # the LATEST break by candle time (the list holds swing and internal breaks in the order found)
            recent_structure=max(state.structures, key=lambda x: x.time) if state.structures else None,
            time=now_ist(),
            note=self._generate_note(state, current_zone)
        )
        # Derived auto-trade plan (long in discount / short in premium, only inside a fresh order
        # block). None/not-in-OB setups are simply not auto-traded; the order engine reads this.
        state.opportunity.trade = derive_smc_trade_plan(
            state, current_zone, current_price, self.config)
        # Decision-support confluence stack for the radar (context for the trader; never an auto gate).
        try:
            from . import confluence_stack
            from .rvol import RvolConfig
            side = (state.opportunity.trade or {}).get('side')
            state.opportunity.confluence = confluence_stack.compute_confluence_stack(
                # SMC uses CUMULATIVE RVOL (day accumulation/distribution) — config `smc_rvol_mode`,
                # independent of ORB's per-bar mode; falls back to the shared `rvol_mode`.
                state, side, rvol_cfg=RvolConfig.from_config(self.config, mode=self.config.get('smc_rvol_mode')))
        except Exception:
            state.opportunity.confluence = None

    def _generate_note(self, state: SMCSymbolState, zone: Optional[SMCZone]) -> str:
        """Generate descriptive note for the opportunity"""
        if not zone:
            return ""

        notes = []

        if zone.zone_type == 'PREMIUM':
            notes.append("In premium zone")
            if state.swing_high and state.swing_high.is_strong:
                notes.append("near strong high - potential reversal")
            elif state.swing_high:
                notes.append("near weak high")
        elif zone.zone_type == 'DISCOUNT':
            notes.append("In discount zone")
            if state.swing_low and state.swing_low.is_strong:
                notes.append("near strong low - potential reversal")
            elif state.swing_low:
                notes.append("near weak low")
        else:
            notes.append("In equilibrium zone")

        if state.order_blocks:
            recent_ob = state.order_blocks[-1]
            notes.append(f"{recent_ob.bias.lower()} order block nearby")

        if state.structures:
            recent_structure = state.structures[-1]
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
                    zhi, zlo = zone_range(state)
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
