#!/usr/bin/env python3
"""Backtest the SMC auto-trade strategy over cached historical candles.

Replays the REAL strategy bar-by-bar — SMCEngine (zones/OBs/FVG/structure) -> score gate ->
derive_smc_trade_plan -> exits — and reports P&L per day/week. Supports:
  - exit style: adaptive (exit engine) vs static (plain stop/target);
  - entry mode: 'raw' (SMC score gate only) vs 'confluence' (also require the Phase-2 weighted
    confluence score >= a threshold, computed from RSI + cumulative RVOL + volume profile + zone/OB/
    structure) — i.e. does the confluence layer improve entry quality?

Stdlib-only. Data = SMC history cache: {symbol: [{at,open,high,low,close,volume}, ...]}.

Usage:  python3 tools/backtest.py <history.json> [--min-score 80] [--capital N] [--risk PCT]
"""
from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from math import floor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from radar.models import Candle, Tick, Instrument            # noqa: E402
from radar.smc_engine import SMCEngine                        # noqa: E402
from radar import confluence, indicators, volume_profile, rvol_cum, smc_luxalgo  # noqa: E402
from server import exit_engine                                # noqa: E402


def _ema(vals, period):
    """Simple EMA of the last values; None if too few. Used by the SMC EMA 5/20 trend filter."""
    if len(vals) < period:
        return None
    k = 2.0 / (period + 1)
    e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


def _daily_ohlc_map(candles):
    """[(date, open, high, low, close)] per session, chronological — for daily-timeframe ADX regime."""
    by = {}
    order = []
    for c in candles:
        d = c.at.date()
        if d not in by:
            by[d] = [c.open, c.high, c.low, c.close]
            order.append(d)
        else:
            o = by[d]
            o[1] = max(o[1], c.high); o[2] = min(o[2], c.low); o[3] = c.close
    return [(d, *by[d]) for d in order]


def _daily_adx(daily, day, period=14):
    """Daily ADX from sessions STRICTLY BEFORE `day` (known at the open) — the textbook regime read."""
    prior = [r for r in daily if r[0] < day]
    if len(prior) < 2 * period + 1:
        return None
    return indicators.adx([r[2] for r in prior], [r[3] for r in prior], [r[4] for r in prior], period)

WARMUP = 101
MIN_RR = 2.0
RVOL_MIN_DAYS = 2        # limited history window -> allow rvol with few prior sessions


# ----------------------------------------------------------------------------- data
def load_history(path: str) -> dict:
    raw = json.loads(open(path, encoding='utf-8').read())
    out = {}
    for sym, arr in raw.items():
        cs = []
        for c in (arr or []):
            if not c:
                continue
            try:
                cs.append(Candle(at=datetime.fromisoformat(c['at']), open=c['open'], high=c['high'],
                                 low=c['low'], close=c['close'], volume=c['volume']))
            except Exception:
                continue
        if len(cs) > WARMUP:
            out[sym] = sorted(cs, key=lambda x: x.at)
    return out


def _day_slots(candles: list[Candle]):
    """Per-bar day string + slot-within-day index, plus {day: [volumes...]} for cumulative RVOL."""
    days, slots = [], []
    by_day_vol = defaultdict(list)
    counter = defaultdict(int)
    for c in candles:
        d = c.at.date().isoformat()
        days.append(d)
        slots.append(counter[d])
        by_day_vol[d].append(c.volume)
        counter[d] += 1
    return days, slots, by_day_vol


# ----------------------------------------------------------------------------- signals
def compute_signals(state, side, candles, i, days, slots, by_day_vol) -> dict:
    """Confluence inputs for a candidate entry at bar i (from engine state + data)."""
    opp = state.opportunity
    closes = [c.close for c in state.candles]
    rsi = indicators.rsi(closes, 14)

    # cumulative RVOL-at-time: today's cum vs prior days' cum at the same slot
    d, slot = days[i], slots[i]
    today_vols = by_day_vol[d][:slot + 1]
    prior = [v for dd, v in by_day_vol.items() if dd < d]
    rvol = rvol_cum.rvol_cumulative(today_vols, prior, idx=slot, min_days=RVOL_MIN_DAYS)

    # volume profile over today's candles so far
    day_start = i - slot
    vp = volume_profile.volume_profile(candles[day_start:i + 1], bins=20)
    price = candles[i].close
    vp_support = 0.5
    if vp:
        if side == 'LONG':
            vp_support = 1.0 if price <= vp['val'] else (0.6 if price <= vp['poc'] else 0.2)
        else:
            vp_support = 1.0 if price >= vp['vah'] else (0.6 if price >= vp['poc'] else 0.2)

    trend = getattr(state, 'trend', 'NEUTRAL')
    return {
        'side': side,
        'zone_strength': 0.8 if (opp and opp.zone in ('DISCOUNT', 'PREMIUM')) else 0.3,
        'ob_strength': 0.8 if (opp and opp.trade and opp.trade.get('in_fresh_ob')) else 0.0,
        'fvg_strength': 0.0,
        'structure': 1 if trend == ('BULLISH' if side == 'LONG' else 'BEARISH') else 0,
        'rvol': rvol,
        'rsi': rsi,
        'vp_support': vp_support,
    }


# ----------------------------------------------------------------------------- sim position
class Pos:
    __slots__ = ('side', 'entry', 'stop', 'target', 'init_stop', 'qty', 'opened_at',
                 'be_moved', 'booked_qty', 'booked_pnl', 'score', 'conf', 'sig',
                 'pend_px', 'pend_qty', 'risk_amt')

    def __init__(self, side, entry, stop, target, qty, opened_at, score, conf, sig=None,
                 pend_px=None, pend_qty=0, risk_amt=None):
        self.side, self.entry, self.stop, self.target = side, entry, stop, target
        self.init_stop, self.qty, self.opened_at = stop, qty, opened_at
        self.be_moved, self.booked_qty, self.booked_pnl = 0, 0, 0.0
        self.score, self.conf, self.sig = score, conf, sig
        # Averaging: a pending 2nd leg (limit at pend_px for pend_qty). risk_amt is the TOTAL ₹ risk of
        # the leg(s) actually on at entry, used for result_r (blended entry + summed qty would misstate it).
        self.pend_px, self.pend_qty = pend_px, pend_qty
        self.risk_amt = risk_amt if risk_amt is not None else abs(entry - stop) * qty


def _close_pnl(p: Pos, exit_price: float) -> float:
    direction = 1 if p.side == 'LONG' else -1
    runner_qty = p.qty - p.booked_qty
    return round((exit_price - p.entry) * runner_qty * direction + p.booked_pnl, 2)


def _manage(p: Pos, bar: Candle, cfg: dict, use_exit_engine: bool):
    fav_px = bar.high if p.side == 'LONG' else bar.low
    adv_px = bar.low if p.side == 'LONG' else bar.high
    if use_exit_engine:
        be_r = float(cfg.get('exit_breakeven_at_r', 0) or 0)
        part_frac = float(cfg.get('exit_partial_frac', 0) or 0)
        part_r = float(cfg.get('exit_partial_at_r', 1.0) or 0)
        if (part_frac > 0 and part_r > 0 and not p.booked_qty
                and exit_engine.reached_r(p.side, p.entry, p.init_stop, fav_px, part_r)):
            bq = int(floor(p.qty * part_frac))
            if bq >= 1:
                rd = exit_engine.r_distance(p.entry, p.init_stop)
                book_px = p.entry + (part_r * rd if p.side == 'LONG' else -part_r * rd)
                p.booked_qty = bq
                p.booked_pnl = round((book_px - p.entry) * bq * (1 if p.side == 'LONG' else -1), 2)
                p.stop = p.entry
                p.be_moved = 1
        if be_r > 0 and not p.be_moved and exit_engine.reached_r(p.side, p.entry, p.init_stop, fav_px, be_r):
            p.stop = p.entry
            p.be_moved = 1
        # Trailing stop: ratchet the stop behind the best price once past +exit_trail_at_r.
        trail_at = float(cfg.get('exit_trail_at_r', 0) or 0)
        trail_dist = float(cfg.get('exit_trail_dist_r', 1.0) or 0)
        rd = exit_engine.r_distance(p.entry, p.init_stop)
        if trail_at > 0 and trail_dist > 0 and rd > 0 and \
                exit_engine.reached_r(p.side, p.entry, p.init_stop, fav_px, trail_at):
            if p.side == 'LONG':
                p.stop = max(p.stop, fav_px - trail_dist * rd)
            else:
                p.stop = min(p.stop, fav_px + trail_dist * rd)
        elapsed_min = (bar.at - p.opened_at).total_seconds() / 60.0
        if bool(cfg.get('exit_velocity_governor', False)) and exit_engine.velocity_exit(
                p.side, p.entry, bar.close, p.target, elapsed_min, bar.at,
                str(cfg.get('exit_mgmt_cutoff', '15:00')), float(cfg.get('exit_velocity_slack', 1.5) or 1.5),
                rps=abs(p.entry - p.init_stop), min_r=float(cfg.get('velocity_min_r', 0) or 0)):
            return bar.close, 'velocity'
    if p.side == 'LONG':
        if adv_px <= p.stop:
            return p.stop, 'stop'
        if fav_px >= p.target:
            return p.target, 'target'
    else:
        if adv_px >= p.stop:
            return p.stop, 'stop'
        if fav_px <= p.target:
            return p.target, 'target'
    if bar.at.strftime('%H:%M') >= '15:15':
        return bar.close, 'squareoff'
    return None


# ----------------------------------------------------------------------------- backtest
def live_dyn_target(opp, side, entry, init_stop, floor_rr):
    """Production's moving SMC target for an OPEN position (order_engine._smc_dyn_target +
    _floor_dyn_target), from the engine's current opportunity for the stock: its plan target when it has
    one, else its nearest strong/weak swing in profit - never nearer than `floor_rr` x the risk. Returns
    the new target, or None to leave the target as it is (stock off the radar, or nothing in profit)."""
    if opp is None:
        return None
    nt = (opp.trade or {}).get('target')
    if not nt:
        if side == 'LONG':
            cands = [c for c in (opp.strong_high, opp.weak_high) if c and c > entry * 1.001]
            nt = min(cands) if cands else None
        else:
            cands = [c for c in (opp.strong_low, opp.weak_low) if c and c < entry * 0.999]
            nt = max(cands) if cands else None
    rd = abs(entry - init_stop)
    if nt and rd and floor_rr > 0:
        nt = max(nt, entry + floor_rr * rd) if side == 'LONG' else min(nt, entry - floor_rr * rd)
    if nt and ((side == 'LONG' and nt > entry) or (side == 'SHORT' and nt < entry)):
        return nt
    return None


def follow_stop(mode, side, entry, init_stop, stop, px, *, swing=None, atr=0.0, noise_pct=0.0, best=None,
                old_target=None, new_target=None):
    """RESEARCH (not in production): where the stop of an open SMC position moves to, or None to leave it.
    `px` is the last completed bar's close. Every mode only ever TIGHTENS the stop and keeps it behind `px`.
      'swing' / 'major'  just behind `swing` (the latest 5-bar / 50-bar swing low for a LONG, high for a
                         SHORT), but never nearer `px` than `noise_pct` % of it (the entry stop's own floor);
      'breakeven'        to the entry once `best` (best price since entry) has reached +1R;
      'trail'            to px -/+ 1R each time the target has been pushed further out."""
    d = 1 if side == 'LONG' else -1
    rd = abs(entry - init_stop)
    if not rd:
        return None
    cand = None
    if mode in ('swing', 'major'):
        if swing and (swing - px) * d < 0:
            buf = max(atr * 0.1, px * 0.0005)
            noise = px * noise_pct / 100.0
            cand = swing - d * buf
            cand = min(cand, px - noise) if d == 1 else max(cand, px + noise)
    elif mode == 'breakeven':
        if best is not None and (best - entry) * d >= rd:
            cand = entry
    elif mode == 'trail':
        had = old_target is not None and ((old_target < entry * 100) if d == 1 else (old_target > 0))
        if had and new_target is not None and (new_target - old_target) * d > 0:
            cand = px - d * rd
    if cand is not None and (cand - stop) * d > 0 and (px - cand) * d > 0:
        return cand
    return None


def nearest_target(side, entry, state, candles, day_start, i):
    """The trader's actual exit: nearest structural level in profit (VP VAH/VAL/POC, swings, day
    extremes) at least 0.1% away — a smaller, higher-probability target than the mechanical 2:1."""
    vp = volume_profile.volume_profile(candles[day_start:i + 1], bins=20)
    levels = []
    if vp:
        levels += [vp['vah'], vp['val'], vp['poc']]
    if getattr(state, 'swing_high', None):
        levels.append(state.swing_high.level)
    if getattr(state, 'swing_low', None):
        levels.append(state.swing_low.level)
    day = candles[day_start:i + 1]
    levels += [max(c.high for c in day), min(c.low for c in day)]
    if side == 'LONG':
        above = [L for L in levels if L and L > entry * 1.001]
        return min(above) if above else None
    below = [L for L in levels if L and L < entry * 0.999]
    return max(below) if below else None


def _daily_atr_pct(candles, lookback=14):
    """Avg daily range % over the last `lookback` sessions — a proxy for Instrument.daily_atr_pct, which
    the live scanner computes in compute_daily_profile but the replay harness otherwise leaves at 0. That
    zero silently made the SMC stop-floor (which scales off daily_atr_pct) a no-op in backtests."""
    from collections import OrderedDict
    days = OrderedDict()
    for c in candles:
        d = c.at.date()
        o = days.get(d)
        if o is None:
            days[d] = [c.high, c.low, c.close]
        else:
            o[0] = max(o[0], c.high); o[1] = min(o[1], c.low); o[2] = c.close
    rngs = [(hi - lo) / cl * 100 for hi, lo, cl in list(days.values())[-lookback:] if cl]
    return sum(rngs) / len(rngs) if rngs else 0.0


def _daily_atr_pct_by_day(candles, lookback=14) -> dict:
    """{date: daily ATR %} known at that session's OPEN - `_daily_atr_pct` over the sessions BEFORE it only
    (audit S-B2: one constant over the whole series, today and the future included, set the stop floor).
    A day with no earlier session in the series keeps the last figure known rather than 0 (no stop floor)."""
    from collections import OrderedDict
    days = OrderedDict()
    for c in candles:
        d = c.at.date()
        o = days.get(d)
        if o is None:
            days[d] = [c.high, c.low, c.close]
        else:
            o[0] = max(o[0], c.high); o[1] = min(o[1], c.low); o[2] = c.close
    out, rngs, known = {}, [], 0.0
    for d, (hi, lo, cl) in days.items():
        last = rngs[-lookback:]
        if last:
            known = sum(last) / len(last)
        out[d] = known                # no session before it: the last figure known (0 only for the very first)
        if cl:
            rngs.append((hi - lo) / cl * 100)
    return out


def run(history, cfg, min_score, max_risk, use_exit_engine=True, entry_mode='raw', conf_min=0,
        target_mode='plan', min_rr=MIN_RR, stop_mode='plan', tight_mult=0.5, regime=False, reg_thr=0.005,
        adx_min=0.0, adx_period=14, averaging=False, avg_frac=0.5, dynamic_target='off',
        ema_filter=False, daily_adx_min=0.0, midday_skip=False, structure_exit=False,
        pyramid=False, pyramid_at_r=1.0, pyramid_add_frac=1.0, structure_break=True,
        runner=False, dynamic_stop='off', full_ticks=False, block_after_stop=False, live_order=True) -> list:
    """...
    Production-faithful SMC exits (2026-12-15):
      dynamic_target='live'  the order engine's own rule (_smc_dyn_target + _floor_dyn_target): each bar an
                             open position is re-aimed at the stock's CURRENT plan target (else its nearest
                             strong/weak swing in profit), never nearer than smc_dynamic_target_min_rr x risk.
      runner=True            smc_runner_target: the trade is opened with NO target (after the R:R gate on the
                             plan's target); with dynamic_target='live' it is then given one on the next bar,
                             exactly as production does.
      full_ticks=True        feed every intrabar price to the engine (low/high/close path) instead of stopping
                             at the first tradeable one, so the opportunity read for an open position is the
                             bar's close - what the live engine holds when the order engine looks.
      block_after_stop=True  smc_block_reentry_after_stop: no re-entry in a stock that was stopped out today.
      live_order=True        (default; audit S-B2) as live: a bar's intrabar prices are fed BEFORE the bar is
                             appended (live sees a bar's ticks while the bar is still forming), and the daily
                             ATR (stop floor) is the one known at each session's open. False = the previous
                             harness (ticks after the bar - its close already known - and one series-wide ATR).
      dynamic_stop           research only (NOT in production): how the stop follows a moving target -
                             'swing'  behind the latest 5-bar swing, 'major' behind the latest 50-bar swing
                                      (both: only ever tighter, and never nearer the price than the entry
                                      stop's noise floor, smc_atr_stop_floor_mult x daily ATR);
                             'breakeven'  to the entry once price has reached +1R;
                             'trail'  each time the target is pushed further out, to (last close - 1R).
    """
    trades = []
    floor_mult = float(cfg.get('smc_atr_stop_floor_mult', 0.5) or 0.5)
    dyn_floor_rr = float(cfg.get('smc_dynamic_target_min_rr', 1.0) or 0)
    max_tps = int(cfg.get('max_trades_per_symbol', 4) or 4)
    mid_start = str(cfg.get('orb_no_entry_start', '12:00') or '12:00')
    mid_end = str(cfg.get('orb_no_entry_end', '13:00') or '13:00')
    for sym, candles in history.items():
        days, slots, by_day_vol = _day_slots(candles)
        datr_by_day = _daily_atr_pct_by_day(candles) if live_order else None
        eng = SMCEngine([Instrument(symbol=sym, daily_atr_pct=(datr_by_day.get(candles[WARMUP].at.date(), 0.0)
                                                               if live_order and len(candles) > WARMUP
                                                               else _daily_atr_pct(candles)))], cfg)
        eng.load_historical_candles(sym, candles[:WARMUP])
        state = eng.states[sym]
        daily = _daily_ohlc_map(candles) if daily_adx_min > 0 else []
        # Opposing-structure exit: absolute-index CHoCH/BOS breaks over the series (checked after entry).
        breaks = list(smc_luxalgo.structure_breaks(candles, 5)) if structure_exit else []
        pos, trades_today, entry_i = None, defaultdict(int), None
        stopped_days = set()
        for i in range(WARMUP, len(candles)):
            bar = candles[i]
            day = days[i]
            if live_order:
                state.info.daily_atr_pct = datr_by_day.get(bar.at.date(), state.info.daily_atr_pct)
            if pos is not None:
                # Structure-exit: close on an OPPOSING CHoCH/BOS after entry (textbook for SMC — the smart-
                # money read has flipped against us). Checked first, exits at this bar's close.
                if structure_exit and entry_i is not None:
                    opp_bias = 'BEARISH' if pos.side == 'LONG' else 'BULLISH'
                    hit = next((b for b in breaks if b['bias'] == opp_bias and entry_i < b['index'] <= i), None)
                    if hit is not None:
                        _pnl = _close_pnl(pos, bar.close)
                        trades.append({'symbol': sym, 'side': pos.side, 'day': day, 'at': bar.at,
                                       'pnl': _pnl, 'result_r': (_pnl / pos.risk_amt) if pos.risk_amt else None,
                                       'reason': 'structure', 'score': pos.score, 'conf': pos.conf,
                                       'sig': pos.sig, 'qty': pos.qty, 't_entry': pos.opened_at, 'entry': pos.entry})
                        pos = None
                # Pyramiding (offensive): add to a WINNER at +pyramid_at_r and trail to the blended breakeven
                # (risk-free add — a trend carries a bigger position, a reversal scratches at BE).
                if pos is not None and pyramid and pos.sig and not pos.sig.get('pyr_done'):
                    P = pos.sig.get('pyr_level')
                    if P is not None and ((bar.high >= P) if pos.side == 'LONG' else (bar.low <= P)):
                        q2 = pos.sig.get('pyr_qty') or 0
                        if q2 >= 1:
                            tot = pos.qty + q2
                            pos.entry = (pos.entry * pos.qty + P * q2) / tot
                            pos.qty = tot
                            pos.stop = pos.entry   # combined breakeven
                        pos.sig['pyr_done'] = True
                # Averaging: fill the pending 2nd leg if price traded to its limit (checked BEFORE the
                # stop/target on this bar — on a bar that sweeps to the limit then the stop, both fill).
                if pos is not None and pos.pend_px is not None and (
                        (pos.side == 'LONG' and bar.low <= pos.pend_px)
                        or (pos.side == 'SHORT' and bar.high >= pos.pend_px)):
                    tot = pos.qty + pos.pend_qty
                    pos.entry = (pos.entry * pos.qty + pos.pend_px * pos.pend_qty) / tot
                    pos.risk_amt += abs(pos.pend_px - pos.init_stop) * pos.pend_qty
                    pos.qty = tot
                    pos.pend_px, pos.pend_qty = None, 0
                # Dynamic target: indicators evolve intraday (VP VAH/VAL/POC, swings, day extremes), so the
                # nearest opposing confluence level moves. 'extend' only ever pushes the target FARTHER (ride
                # a strengthening move, never cut it short); 'symmetric' tracks the current nearest level in
                # profit either way (can pull the exit IN). Recomputed each bar from levels known up to i.
                if pos is not None and dynamic_target in ('extend', 'symmetric'):
                    nt = nearest_target(pos.side, pos.entry, state, candles, i - slots[i], i)
                    if nt is not None:
                        if dynamic_target == 'extend':
                            pos.target = max(pos.target, nt) if pos.side == 'LONG' else min(pos.target, nt)
                        elif (pos.side == 'LONG' and nt > pos.entry) or (pos.side == 'SHORT' and nt < pos.entry):
                            pos.target = nt   # symmetric
                if pos is not None and dynamic_target == 'live':
                    old_target = pos.target
                    nt = live_dyn_target(state.opportunity, pos.side, pos.entry, pos.init_stop, dyn_floor_rr)
                    if nt is not None:                         # the engine's read at the previous bar's close
                        pos.target = nt
                    if dynamic_stop != 'off':
                        d_ = 1 if pos.side == 'LONG' else -1
                        seen = candles[entry_i:i]
                        ns = follow_stop(
                            dynamic_stop, pos.side, pos.entry, pos.init_stop, pos.stop, candles[i - 1].close,
                            swing=getattr((state.internal_low if d_ == 1 else state.internal_high)
                                          if dynamic_stop == 'swing' else
                                          (state.swing_low if d_ == 1 else state.swing_high), 'level', None),
                            atr=getattr(state, 'atr', 0) or 0,
                            noise_pct=(getattr(state.info, 'daily_atr_pct', 0) or 0) * floor_mult,
                            best=(max(c.high for c in seen) if d_ == 1 else min(c.low for c in seen)),
                            old_target=old_target, new_target=pos.target)
                        if ns is not None:
                            pos.stop = ns
                res = _manage(pos, bar, cfg, use_exit_engine) if pos is not None else None
                if res is not None:
                    ex, reason = res
                    _pnl = _close_pnl(pos, ex)
                    _risk = pos.risk_amt
                    if reason == 'stop':
                        stopped_days.add(day)
                    trades.append({'symbol': sym, 'side': pos.side, 'day': day, 'at': bar.at,
                                   'pnl': _pnl, 'result_r': (_pnl / _risk) if _risk else None,
                                   'reason': reason, 'score': pos.score, 'conf': pos.conf,
                                   'sig': pos.sig, 'qty': pos.qty, 't_entry': pos.opened_at, 'entry': pos.entry})
                    pos = None
            if not live_order:
                eng.process_candle(sym, bar)
            # Intrabar tick simulation (fidelity): live runs the SMC opportunity on EVERY tick, so it
            # catches OB-taps / liquidity sweeps that happen mid-bar and revert by the close. The old
            # close-only sampling only saw a tap when the CLOSE itself landed in the OB, so it missed
            # ~90% of entries (30 SMC trades/20d in backtest vs ~16/day live). A bar's [low, high] range
            # contains every intrabar price, so feed the extremes along a plausible path (up-bar: low
            # then high; down-bar: high then low) and take the FIRST tick that makes the setup tradeable
            # — the live-equivalent tap. (Not true tick replay — that's the P2 tickstore path — but far
            # closer, and it no longer under-models capital contention.)
            _opp = None
            for _px in ([bar.low, bar.high, bar.close] if bar.close >= bar.open
                        else [bar.high, bar.low, bar.close]):
                eng.process_tick(sym, Tick(symbol=sym, price=_px, time=bar.at))
                _o = state.opportunity
                if _opp is None and _o and _o.trade and (_o.score or 0) >= min_score:
                    _opp = _o
                    if not full_ticks:
                        break
            if live_order:
                eng.process_candle(sym, bar)        # the bar closes after its prices were seen
            if pos is None and bar.at.strftime('%H:%M') < '15:00' and trades_today[day] < max_tps \
                    and not (block_after_stop and day in stopped_days):
                opp = _opp
                if opp and (opp.score or 0) >= min_score and opp.trade:
                    if adx_min > 0:   # regime filter: only enter when a real trend is present (not chop)
                        lo = max(0, i - 2 * adx_period - 2)
                        ax = indicators.adx([c.high for c in candles[lo:i + 1]],
                                            [c.low for c in candles[lo:i + 1]],
                                            [c.close for c in candles[lo:i + 1]], adx_period)
                        if ax is None or ax['adx'] < adx_min:
                            continue
                    if midday_skip and mid_start <= bar.at.strftime('%H:%M') < mid_end:
                        continue                              # time-of-day dead-zone skip
                    if daily_adx_min > 0:                     # daily-timeframe trend regime (known at open)
                        dax = _daily_adx(daily, bar.at.date(), adx_period)
                        if dax is None or dax['adx'] < daily_adx_min:
                            continue
                    pl = opp.trade
                    # Honor the live confluence gate (strong-level + VP-confluence), exactly like the
                    # order engine's `_auto_trade_smc` does: under the level engine, a plan is auto-tradeable
                    # ONLY when plan['confluence'] is True. Without this, the harness enters on bare taps and
                    # silently ignores the gates (the bug that made strong/VP look like no-ops).
                    if cfg.get('use_level_engine') and not pl.get('confluence'):
                        continue
                    side, e, s, t, rr = (pl.get('side'), pl.get('entry'), pl.get('stop'),
                                         pl.get('target'), pl.get('rr'))
                    if side in ('LONG', 'SHORT') and cfg.get('smc_rule_d'):
                        from radar.smc_engine import rule_d_why   # production's rule D, same code
                        if rule_d_why(pl, side):
                            continue                          # rule D: with VWAP, first return to the block
                    if structure_break and side in ('LONG', 'SHORT'):
                        # Production's rule (order_engine._smc_after_structure_break): only after a BOS/CHoCH in the
                        # trade's direction, today, from a candle at or after 09:30.
                        if (bar.at + timedelta(minutes=5)).strftime('%H:%M') < '10:00':
                            continue                          # production opens no SMC trade before 10:00
                        rs = opp.recent_structure
                        if not (rs is not None and rs.bias == ('BULLISH' if side == 'LONG' else 'BEARISH')
                                and rs.time.date() == bar.at.date() and rs.time.strftime('%H:%M') >= '09:30'):
                            continue
                    if side in ('LONG', 'SHORT') and e and s and t:
                        if ema_filter:                        # trade only WITH the EMA 5/20 trend
                            cl = [c.close for c in candles[i - slots[i]:i + 1]]
                            e5, e20 = _ema(cl, 5), _ema(cl, 20)
                            if e5 is None or e20 is None or ((e5 <= e20) if side == 'LONG' else (e5 >= e20)):
                                continue
                        if regime:   # trade only WITH a strong intraday move (trend, not chop)
                            d_open = candles[i - slots[i]].open
                            dret = (bar.close - d_open) / d_open if d_open else 0
                            if (side == 'LONG' and dret < reg_thr) or (side == 'SHORT' and dret > -reg_thr):
                                continue
                        atr = getattr(state, 'atr', 0) or 0
                        if stop_mode == 'tight' and atr > 0:
                            s = e - tight_mult * atr if side == 'LONG' else e + tight_mult * atr
                        elif stop_mode == 'structure':
                            sl = getattr(state, 'swing_low', None)
                            sh = getattr(state, 'swing_high', None)
                            if side == 'LONG' and sl and sl.level < e:
                                s = sl.level
                            elif side == 'SHORT' and sh and sh.level > e:
                                s = sh.level
                        if target_mode == 'run':
                            # let it run: no fixed target — exit only on the stop or the 15:15 square-off
                            t = e * 1000 if side == 'LONG' else 0.0
                            rr = abs(t - e) / abs(e - s) if abs(e - s) else 0
                        elif target_mode == 'nearest':
                            nt = nearest_target(side, e, state, candles, i - slots[i], i)
                            if nt is None:
                                continue
                            t = nt
                            risk = abs(e - s)
                            rr = (abs(t - e) / risk) if risk else 0
                        if rr is None or rr < min_rr:
                            continue
                        if runner:                            # opened with no target (after the R:R gate above)
                            t = e * 1000 if side == 'LONG' else 0.0
                        sig = compute_signals(state, side, candles, i, days, slots, by_day_vol)
                        conf = confluence.confluence_score(sig)['score']
                        if entry_mode == 'confluence' and conf < conf_min:
                            continue
                        rps = abs(e - s)
                        if averaging and pl.get('in_fresh_ob') and rps:
                            # OB-tap only (not sweeps): two half-risk legs, leg 2 limit avg_frac into the OB.
                            A = e - avg_frac * (e - s) if side == 'LONG' else e + avg_frac * (s - e)
                            q1 = int(floor((max_risk / 2) / rps))
                            r2 = abs(A - s)
                            q2 = int(floor((max_risk / 2) / r2)) if r2 else 0
                            if q1 >= 1:
                                pos = Pos(side, e, s, t, q1, bar.at, opp.score, conf, sig,
                                          pend_px=(A if q2 >= 1 else None), pend_qty=(q2 if q2 >= 1 else 0),
                                          risk_amt=rps * q1)
                                trades_today[day] += 1
                                entry_i = i
                        else:
                            qty = int(floor(max_risk / rps)) if rps else 0
                            if qty >= 1:
                                if pyramid:   # plan the +pyramid_at_r add level + add size now
                                    P = e + pyramid_at_r * rps if side == 'LONG' else e - pyramid_at_r * rps
                                    sig = {**sig, 'pyr_level': P, 'pyr_done': False,
                                           'pyr_qty': int(qty * pyramid_add_frac)}
                                pos = Pos(side, e, s, t, qty, bar.at, opp.score, conf, sig)
                                trades_today[day] += 1
                                entry_i = i
        if pos is not None:
            last = candles[-1]
            trades.append({'symbol': sym, 'side': pos.side, 'day': last.at.date().isoformat(),
                           'at': last.at, 'pnl': _close_pnl(pos, last.close), 'reason': 'eod',
                           'score': pos.score, 'conf': pos.conf, 'sig': pos.sig, 'qty': pos.qty, 't_entry': pos.opened_at, 'entry': pos.entry})
    return trades


def summary(trades):
    wins = sum(1 for t in trades if t['pnl'] > 0)
    total = round(sum(t['pnl'] for t in trades), 0)
    by_day = defaultdict(float)
    for t in trades:
        by_day[t['day']] += t['pnl']
    return len(trades), wins, total, dict(by_day)


def main():
    args = sys.argv[1:]
    if not args:
        print('usage: backtest.py <history.json> [--min-score N] [--capital N] [--risk PCT]')
        sys.exit(1)
    path = args[0]
    def opt(n, d):
        return float(args[args.index(n) + 1]) if n in args else d
    min_score = int(opt('--min-score', 80))
    capital, risk = opt('--capital', 196000), opt('--risk', 1.0)
    max_risk = capital * risk / 100.0
    cfg = json.loads(open(os.path.join(os.path.dirname(__file__), '..', 'config.json')).read())
    history = load_history(path)
    print(f'Loaded {len(history)} symbols from {path}  |  score>={min_score}  ₹{max_risk:.0f}/trade\n')

    experiments = [
        ('STATIC raw entry',              dict(use_exit_engine=False, entry_mode='raw')),
        ('STATIC + confluence>=60 entry', dict(use_exit_engine=False, entry_mode='confluence', conf_min=60)),
        ('STATIC + confluence>=70 entry', dict(use_exit_engine=False, entry_mode='confluence', conf_min=70)),
        ('ADAPTIVE raw entry',            dict(use_exit_engine=True, entry_mode='raw')),
    ]
    print(f'{"experiment":34} {"trades":>7} {"win%":>5} {"P&L":>12}')
    for label, kw in experiments:
        n, w, tot, _ = summary(run(history, cfg, min_score, max_risk, **kw))
        print(f'{label:34} {n:>7} {(100*w//max(n,1)):>4}% ₹{tot:>11,.0f}')


if __name__ == '__main__':
    main()
