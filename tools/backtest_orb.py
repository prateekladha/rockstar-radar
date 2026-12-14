"""ORB backtest harness — replay captured history through the ORB RadarEngine, enter on RETEST_READY,
simulate stop/target/square-off exits, report P&L.

Why separate from backtest.py: that harness drives the SMCEngine; this one drives the ORB RadarEngine
(radar/engine.py), which has a per-day opening range + per-slot RVOL baselines. So we use a FRESH engine
per day (clean OR) seeded with a baseline built from the prior `baseline_len` sessions — the same shape as
live warm-up. Reuses backtest.py's Pos / _manage / _close_pnl / _daily_atr_pct so metrics are comparable.

Usage (programmatic):
    import backtest_orb as obt
    trades = obt.run_orb(history, cfg, max_risk, min_rr=2.0, adx_min=0)
"""
import os
import sys
from collections import defaultdict
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))                 # tools/
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root

import backtest as smcbt  # noqa: E402  (load_history, Pos, _manage, _close_pnl, _daily_atr_pct)
from radar.engine import RadarEngine  # noqa: E402
from radar.rvol import build_baseline  # noqa: E402
from radar.models import Instrument, Tick  # noqa: E402
from radar.indicators import adx as _adx, ema as _ema, fib_pivots as _fib  # noqa: E402
from radar.volume_profile import volume_profile as _vp  # noqa: E402
from radar import smc_luxalgo  # noqa: E402


def _source_target(mode, side, entry, prev_ohlc, prev_bars):
    """Target from a specific indicator source (prior session), for the #C 'which target is best' test.
    'fib' = nearest Fibonacci pivot beyond entry; 'vp' = prior-day Value-Area edge (VAH long / VAL short).
    Returns None when that source has no level beyond entry (caller falls back to the structural target)."""
    if mode == 'fib' and prev_ohlc:
        fp = _fib(prev_ohlc[1], prev_ohlc[2], prev_ohlc[3])     # (high, low, close)
        if side == 'LONG':
            above = sorted(v for k, v in fp.items() if k[0] == 'R' and v > entry)
            return above[0] if above else None
        below = sorted((v for k, v in fp.items() if k[0] == 'S' and v < entry), reverse=True)
        return below[0] if below else None
    if mode == 'vp' and prev_bars:
        vp = _vp(prev_bars)
        if vp:
            if side == 'LONG' and vp['vah'] > entry:
                return vp['vah']
            if side == 'SHORT' and vp['val'] < entry:
                return vp['val']
    return None

NEW_ENTRY_CUTOFF = '15:00'   # stop opening new ORB positions after this


def _by_day(candles):
    d = defaultdict(list)
    for c in candles:
        d[c.at.date()].append(c)
    return d


def _daily_ohlc(by_day):
    """Collapse intraday bars to one OHLC per day, chronological."""
    out = []
    for d in sorted(by_day):
        bars = by_day[d]
        out.append((d, bars[0].open, max(b.high for b in bars),
                    min(b.low for b in bars), bars[-1].close))
    return out


def _daily_adx_upto(daily, day, period=14):
    """Daily-timeframe ADX computed from sessions STRICTLY BEFORE `day` (so it's known at the open).
    This is the textbook regime use — is the stock trending day-to-day — unlike intraday ADX, which
    isn't computable yet when morning ORB retests fire."""
    prior = [row for row in daily if row[0] < day]
    if len(prior) < 2 * period + 1:
        return None
    return _adx([r[2] for r in prior], [r[3] for r in prior], [r[4] for r in prior], period)


def _confluence_target(entry, side, structural, fib, vp, band_pct=0.4):
    """#C/#3 confluence target: when >=2 sources agree within `band_pct`% of each other, target their MEAN
    (a level several methods point to is a stronger magnet). Otherwise fall back to the structural target.
    Weights are implicit/equal here — reliable per-source weights need more out-of-sample data (40d would
    overfit); this tests whether AGREEMENT alone (combining > picking one) helps."""
    cands = [x for x in (structural, fib, vp) if x is not None]
    if side == 'LONG':
        cands = [x for x in cands if x > entry]
    else:
        cands = [x for x in cands if x < entry]
    if len(cands) < 2:
        return structural
    cands.sort()
    best = None
    for i in range(len(cands)):
        grp = [c for c in cands if abs(c - cands[i]) / cands[i] * 100 <= band_pct]
        if len(grp) >= 2 and (best is None or len(grp) > len(best)):
            best = grp
    return (sum(best) / len(best)) if best else structural


def _orb_dyn_target(side, entry, day_bars_upto, prev_ohlc):
    """ORB analog of the SMC nearest_target: the nearest opposing level IN PROFIT from the evolving pool —
    intraday day-high/low so far (the piece that actually moves during the trade), prior-day H/L, and Fib
    pivots. Used by the dynamic-target modes. None if no level sits beyond 0.1% in the trade direction."""
    levels = []
    if day_bars_upto:
        levels += [max(b.high for b in day_bars_upto), min(b.low for b in day_bars_upto)]
    if prev_ohlc:
        levels += [prev_ohlc[1], prev_ohlc[2]]
        fp = _fib(prev_ohlc[1], prev_ohlc[2], prev_ohlc[3])
        levels += [v for v in fp.values() if v]
    if side == 'LONG':
        cands = [L for L in levels if L and L > entry * 1.001]
        return min(cands) if cands else None
    cands = [L for L in levels if L and L < entry * 0.999]
    return max(cands) if cands else None


def _instrument_for(sym, by_day, day, fallback_atr):
    """The instrument the live selection would hand the engine on `day`: built from the DAILY bars of the
    sessions before it (here aggregated from the intraday history), exactly as the scanner does each
    morning. None when there are fewer than 15 earlier sessions: the caller skips such a day, so a run
    never mixes days judged with levels and days judged without."""
    from datetime import datetime, time
    from radar.models import Candle
    from radar.selecting import compute_daily_profile
    daily = []
    for dd in sorted(by_day):
        if dd >= day:
            break
        bars = by_day[dd]
        if not bars:
            continue
        daily.append(Candle(at=datetime.combine(dd, time(0, 0), tzinfo=bars[0].at.tzinfo), open=bars[0].open,
                            high=max(b.high for b in bars), low=min(b.low for b in bars), close=bars[-1].close,
                            volume=sum(b.volume for b in bars)))
    return compute_daily_profile(sym, 'Unclassified', daily, day) if len(daily) >= 15 else None


def run_orb(history, cfg, max_risk, min_rr=2.0, adx_min=0.0, adx_period=14,
            baseline_len=20, use_exit_engine=False, daily_adx_min=0.0, target_mode='plan',
            ema_filter=False, structure_exit=False, averaging=False, avg_pullback_frac=0.5,
            pyramid=False, pyramid_at_r=1.0, pyramid_add_frac=1.0,
            dynamic_target='off', midday_skip=False, hold_to_close=False, live_levels=True) -> list:
    """Replay each symbol day-by-day through a fresh ORB engine; return a list of trade dicts shaped like
    backtest.run() (symbol, side, day, at, pnl, result_r, reason, qty).

    `live_levels` (default on): give each day's engine the instrument the LIVE morning selection would have
    built - prior-session high/low/close, the last 20 sessions' highs and lows as resistance/support, last
    week's and month's range (radar.selecting.compute_daily_profile, from sessions strictly before the day).
    Those levels decide the retest's target and so its reward-to-risk test. Without them (the old harness:
    a bare instrument) the replay could not see most targets and judged breakouts differently from live -
    on 2026-12-14 it disagreed with the live engine on 10 of 18 breakouts and missed the day's one trade."""
    trades = []
    _MID_START = str(cfg.get('orb_no_entry_start', '12:00') or '12:00')
    _MID_END = str(cfg.get('orb_no_entry_end', '13:00') or '13:00')
    for sym, candles in history.items():
        if len(candles) < 2:
            continue
        datr = smcbt._daily_atr_pct(candles)
        by_day = _by_day(candles)
        daily = _daily_ohlc(by_day) if daily_adx_min > 0 else None
        for d in sorted(by_day):
            bl = build_baseline(candles, cutoff=d, length=baseline_len)
            if not bl.get('bar') and not bl.get('cum'):
                continue   # not enough prior history to compute RVOL -> engine can't score
            if daily_adx_min > 0:                        # daily-timeframe regime gate (known at the open)
                dax = _daily_adx_upto(daily, d)
                if dax is None or dax['adx'] < daily_adx_min:
                    continue
            inst = _instrument_for(sym, by_day, d, datr) if live_levels else Instrument(symbol=sym, daily_atr_pct=datr)
            if inst is None:
                continue   # too little history to build the live levels for this day
            eng = RadarEngine([inst], cfg, d, mode='REPLAY')
            eng.set_baseline(sym, bl)
            st = eng.states[sym]
            day_bars = by_day[d]
            delta = (day_bars[1].at - day_bars[0].at) if len(day_bars) > 1 else timedelta(minutes=5)
            # Precompute the day's internal (size-5) structure breaks once; a break is actionable at its
            # own bar index (no lookahead — it crosses a pivot established `size` bars earlier).
            day_breaks = list(smc_luxalgo.structure_breaks(day_bars, 5)) if structure_exit else []
            prev = next((dd for dd in reversed(sorted(by_day)) if dd < d), None)   # prior session (fib/vp)
            prev_bars = by_day[prev] if prev is not None else None
            prev_ohlc = ((prev_bars[0].open, max(b.high for b in prev_bars),
                          min(b.low for b in prev_bars), prev_bars[-1].close) if prev_bars else None)
            pos, prev_state, entry_i = None, None, None
            for i, bar in enumerate(day_bars):
                if pos is not None and averaging and pos.sig and not pos.sig.get('added'):
                    A = pos.sig.get('add_level')        # add leg 2 when price pulls back to the planned level
                    if A is not None and ((bar.low <= A) if pos.side == 'LONG' else (bar.high >= A)):
                        q2 = pos.sig.get('add_qty') or 0
                        if q2 >= 1:
                            tot = pos.qty + q2
                            pos.entry = (pos.entry * pos.qty + A * q2) / tot   # blended avg entry
                            pos.qty = tot                                       # init_stop (R basis) unchanged
                            pos.risk_amt += abs(A - pos.init_stop) * q2         # leg 2 adds its own risk
                        pos.sig['added'] = True
                # PYRAMIDING (offensive averaging — grow WINNERS, not reduce losers): once price runs to
                # +pyramid_at_r, ADD a leg at that level and trail the stop to the blended breakeven, so the
                # whole position is risk-free afterward. A trend then carries a BIGGER position to target;
                # a reversal scratches at BE. R basis (risk_amt) stays the original 1R.
                if pos is not None and pyramid and pos.sig and not pos.sig.get('pyr_done'):
                    P = pos.sig.get('pyr_level')
                    if P is not None and ((bar.high >= P) if pos.side == 'LONG' else (bar.low <= P)):
                        q2 = pos.sig.get('pyr_qty') or 0
                        if q2 >= 1:
                            tot = pos.qty + q2
                            pos.entry = (pos.entry * pos.qty + P * q2) / tot    # blended entry
                            pos.qty = tot
                            pos.stop = pos.entry                               # combined breakeven: no loss
                        pos.sig['pyr_done'] = True
                if pos is not None and structure_exit:   # exit on an OPPOSING CHoCH/BOS after entry
                    opp = 'BEARISH' if pos.side == 'LONG' else 'BULLISH'
                    hit = next((b for b in day_breaks
                                if b['bias'] == opp and entry_i < b['index'] <= i), None)
                    if hit is not None:
                        pnl = smcbt._close_pnl(pos, bar.close)
                        risk = pos.risk_amt
                        trades.append({'symbol': sym, 'side': pos.side, 'day': str(d), 'at': bar.at,
                                       'pnl': pnl, 'result_r': (pnl / risk) if risk else None,
                                       'reason': 'structure', 't_entry': pos.opened_at, 'entry': pos.entry, 'qty': pos.qty, 'score': pos.score,
                                       **(pos.sig or {})})
                        pos = None
                if pos is not None and dynamic_target != 'off':   # ORB evolving-target (mirror of SMC)
                    nt = _orb_dyn_target(pos.side, pos.entry, day_bars[:i + 1], prev_ohlc)
                    if nt is not None:
                        if dynamic_target == 'extend':
                            pos.target = max(pos.target, nt) if pos.side == 'LONG' else min(pos.target, nt)
                        elif (pos.side == 'LONG' and nt > pos.entry) or (pos.side == 'SHORT' and nt < pos.entry):
                            pos.target = nt
                if pos is not None:                      # manage an open position first
                    res = smcbt._manage(pos, bar, cfg, use_exit_engine)
                    if res is not None:
                        ex, reason = res
                        pnl = smcbt._close_pnl(pos, ex)
                        risk = pos.risk_amt
                        trades.append({'symbol': sym, 'side': pos.side, 'day': str(d), 'at': bar.at,
                                       'pnl': pnl, 'result_r': (pnl / risk) if risk else None,
                                       'reason': reason, 't_entry': pos.opened_at, 'entry': pos.entry, 'qty': pos.qty, 'score': pos.score, **(pos.sig or {})})
                        pos = None
                # Drive the state machine the way the live feed does: the OR/WATCH/READY/breakout-approach
                # logic runs on TICKS (update_tick); CONFIRMED/RETEST land on the closed bar. Feed a tick
                # at the bar close, then the authoritative bar. received_at=bar.at keeps it non-stale.
                eng.update_tick(Tick(symbol=sym, price=bar.close, time=bar.at), received_at=bar.at)
                eng.ingest_closed_bar(sym, bar, observed_at=bar.at + delta, provisional=False)
                # Enter only on the TRANSITION into RETEST_READY (it's a persistent state — otherwise we'd
                # re-enter the same setup every bar after it closes).
                hhmm = bar.at.strftime('%H:%M')
                in_midday = midday_skip and _MID_START <= hhmm < _MID_END
                enter_now = (pos is None and hhmm < NEW_ENTRY_CUTOFF and not in_midday
                             and st.state == 'RETEST_READY' and prev_state != 'RETEST_READY'
                             and st.entry and st.stop and st.target and st.side)
                if enter_now:
                    e, s, side = st.entry, st.stop, st.side
                    risk = abs(e - s)
                    t = st.target                        # 'plan' = engine's target (nearest prior level)
                    if target_mode == 'rr2':             # fixed 2R target
                        t = e + 2 * risk if side == 'LONG' else e - 2 * risk
                    elif target_mode == 'rr3':           # fixed 3R target
                        t = e + 3 * risk if side == 'LONG' else e - 3 * risk
                    elif target_mode in ('fib', 'vp'):   # indicator-source target; fall back to structural
                        src = _source_target(target_mode, side, e, prev_ohlc, prev_bars)
                        if src is not None:
                            t = src
                    elif target_mode == 'confluence':    # #3: target where >=2 sources agree, else structural
                        t = _confluence_target(e, side, st.target,
                                               _source_target('fib', side, e, prev_ohlc, prev_bars),
                                               _source_target('vp', side, e, prev_ohlc, prev_bars))
                    rr = (abs(t - e) / risk) if risk else 0
                    ok = rr >= min_rr
                    if ok and ema_filter:                # only trade WITH the EMA5/EMA20 trend
                        cl = [c.close for c in day_bars if c.at <= bar.at]
                        e5, e20 = _ema(cl, 5), _ema(cl, 20)
                        if e5 is None or e20 is None:
                            ok = False
                        else:
                            ok = (e5 > e20) if side == 'LONG' else (e5 < e20)
                    if ok and adx_min > 0:               # regime filter (ORB = trend-following)
                        upto = [c for c in day_bars if c.at <= bar.at]
                        ax = _adx([c.high for c in upto], [c.low for c in upto],
                                  [c.close for c in upto], adx_period)
                        ok = ax is not None and ax['adx'] >= adx_min
                    if ok and hold_to_close:
                        # Same trade selection (the plan's R:R filter above still applies), but no profit
                        # target: the trade ends at its stop or at the session close.
                        t = e + 1000 * risk if side == 'LONG' else e - 1000 * risk
                    if ok:
                        op = st.opening
                        factors = {'rvol': round(st.rvol, 2) if st.rvol is not None else None,
                                   'rr': round(rr, 2),
                                   'or_width': round((op.high - op.low) / op.open * 100, 3) if op else None,
                                   'hhmm': bar.at.strftime('%H:%M')}
                        if averaging:
                            # Pre-planned 2-leg entry within the SAME total risk cap (not martingale): leg 1
                            # at the retest (E), leg 2 at a better level A between E and the stop. Split the
                            # risk budget 50/50 so if BOTH fill total risk == cap; if only leg 1 fills, risk
                            # is half (and we keep the full target). Averaging improves the entry when price
                            # pulls back to A before target.
                            A = e - avg_pullback_frac * (e - s) if side == 'LONG' else e + avg_pullback_frac * (s - e)
                            q1 = int((max_risk / 2) / risk) if risk else 0
                            q2 = int((max_risk / 2) / abs(A - s)) if abs(A - s) else 0
                            if q1 >= 1:
                                factors.update({'add_level': A, 'add_qty': q2, 'added': False})
                                pos = smcbt.Pos(side, e, s, t, q1, bar.at, st.score or 0, 0, factors)
                                entry_i = i
                        else:
                            qty = int(max_risk / risk) if risk else 0
                            if qty >= 1:
                                if pyramid:   # plan the add level (+pyramid_at_r) + add size now
                                    P = e + pyramid_at_r * risk if side == 'LONG' else e - pyramid_at_r * risk
                                    factors.update({'pyr_level': P, 'pyr_done': False,
                                                    'pyr_qty': int(qty * pyramid_add_frac)})
                                pos = smcbt.Pos(side, e, s, t, qty, bar.at, st.score or 0, 0, factors)
                                entry_i = i
                prev_state = st.state
            if pos is not None:                          # square off at EOD
                last = day_bars[-1]
                pnl = smcbt._close_pnl(pos, last.close)
                risk = pos.risk_amt
                trades.append({'symbol': sym, 'side': pos.side, 'day': str(d), 'at': last.at,
                               'pnl': pnl, 'result_r': (pnl / risk) if risk else None,
                               'reason': 'square_off', 't_entry': pos.opened_at, 'entry': pos.entry, 'qty': pos.qty, 'score': pos.score, **(pos.sig or {})})
    return trades


def _summary(trades):
    rr = [t['result_r'] for t in trades if t.get('result_r') is not None]
    pnl = sum(t['pnl'] for t in trades if t.get('pnl') is not None)
    w = sum(1 for r in rr if r > 0) / len(rr) if rr else 0
    a = sum(rr) / len(rr) if rr else 0
    return len(trades), w, a, pnl


if __name__ == '__main__':
    from radar.utils import load_config
    hist = smcbt.load_history(sys.argv[1])
    cfg = load_config()
    mr = float(cfg['capital_inr']) * float(cfg['risk_pct']) / 100
    for label, adxm in [('ORB adx OFF', 0), ('ORB adx>=20', 20), ('ORB adx>=25', 25), ('ORB adx>=30', 30)]:
        n, w, a, p = _summary(run_orb(hist, cfg, mr, min_rr=2.0, adx_min=adxm))
        print('%-18s trades %4d  win %3.0f%%  avg_r %+0.3f  pnl %+11.0f' % (label, n, w * 100, a, p))
