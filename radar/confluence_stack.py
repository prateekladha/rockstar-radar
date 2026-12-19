"""Compute the trader's full confluence stack from live SMC state — for DECISION SUPPORT.

Pulls together everything the trader reads (RSI, Fibonacci pivots, volume profile VAH/VAL/POC + shape,
cumulative RVOL, structure trend/event) plus the weighted confluence score, into one dict attached to
each SMC opportunity and shown on the radar. This is to AMPLIFY the trader's judgment — the backtest
proved these signals have no standalone mechanical edge, so the score is context, never an auto gate.

Pure: a function of the symbol's candle buffer + state. Degrades gracefully (None fields) when the
in-memory buffer lacks the history a given indicator needs.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Optional

from . import indicators, volume_profile, confluence


_UNSET = object()


def compute_confluence_stack(state, side: Optional[str] = None, rvol_cfg=None, session_date=_UNSET,
                             config: Optional[dict] = None) -> Optional[dict]:
    """`session_date`: the date of the session as the ENGINE knows it (the date of the latest live candle it
    processed; None while no live candle has arrived). When given and the buffer's last bar is from another
    date, the buffer holds no bar of the current session yet: "today's" figures (volume profile, cumulative
    RVOL) are None instead of yesterday's, and the pivots come from the last complete session in the buffer.
    Not given (direct callers): "today" is the last date in the buffer, as before."""
    candles = getattr(state, 'candles', None)
    if not candles:
        return None
    closes = [c.close for c in candles]
    # With smc_incremental_structure on (the 2026-12-19 audit fixes): the price the setup is read at is the
    # live tick (the opportunity is rebuilt on every tick), the structure event is the latest break by candle
    # time and the FVG input is real. Off: exactly the previous figures.
    try:
        from .smc_engine import incremental_structure_on
        fixes = bool(config) and incremental_structure_on(config)
    except Exception:
        fixes = False
    lt = getattr(state, 'last_tick', None)
    price = lt.price if fixes and lt is not None and getattr(lt, 'price', None) else closes[-1]

    by_day = defaultdict(list)
    for c in candles:
        by_day[c.at.date()].append(c)
    all_days = sorted(by_day)
    today = all_days[-1]
    today_candles = by_day[today]
    prior_days = all_days[:-1]
    no_session_bar = session_date is not _UNSET and session_date != today
    if no_session_bar:
        # Before the first live bar of the session the newest bars are the PREVIOUS session's: that session
        # is complete (the pivot source) and there is nothing of today to profile or to compare volume with.
        today_candles, prior_days = [], all_days

    # RSI
    rsi = indicators.rsi(closes, 14)

    # Fibonacci pivots from the previous session in the buffer
    pivots = None
    if prior_days:
        pc = by_day[prior_days[-1]]
        try:
            pivots = indicators.fib_pivots(max(c.high for c in pc), min(c.low for c in pc), pc[-1].close)
        except ValueError:
            pivots = None

    # Volume profile over today's candles
    try:
        vp_bins = int((config or {}).get('vp_bins') or 20)
    except (TypeError, ValueError):
        vp_bins = 20
    vp_full = volume_profile.volume_profile(today_candles, bins=vp_bins) if len(today_candles) >= 5 else None
    vp = {k: vp_full[k] for k in ('vah', 'val', 'poc', 'shape')} if vp_full else None

    # RVOL — the ONE product-wide metric in the user's configured mode (radar.rvol). state.candles is
    # capped ~150 bars (about two sessions) upstream, too few for the baseline, so the engine keeps each
    # session's volumes separately (state.vol_sessions, filled from the full history before the trim):
    # RVOL = that stored baseline + today's bars in the buffer, the same number the full history gives.
    # A state without that store (plain candle buffer) is computed from the buffer as before.
    # The live scanner hands each stock the full-lookback baseline (state.rvol_baseline, the ORB engine's own):
    # used whenever it was built for this session with this lookback.
    from . import rvol as _rvol
    _cfg = rvol_cfg or _rvol.RvolConfig()
    sessions = getattr(state, 'vol_sessions', None)
    shared = getattr(state, 'rvol_baseline', None)
    unbarred = list(getattr(state, 'unbarred', None) or ())        # a feed outage's volume (in no bar)
    if no_session_bar:
        rvolc = None               # no bar of this session yet: yesterday's closing RVOL is not today's
    elif getattr(state, 'rvol_incomplete', False) and _cfg.mode != 'per_bar':
        rvolc = None               # a restart's bars are still being re-pulled: no understated figure
    elif shared and _rvol.baseline_fits(shared, _cfg, today):
        rvolc = _rvol.rvol_today(_cfg, shared, today_candles, unbarred=unbarred)
    elif sessions is None:
        rvolc = _rvol.rvol_from_candles(_cfg, candles)
    else:
        try:
            rvolc = _rvol.rvol_from_sessions(_cfg, sessions, getattr(state, 'rvol_cache', None),
                                             today_candles, buffer_starts_today=not prior_days,
                                             unbarred=unbarred)
        except Exception:
            rvolc = None           # RVOL is context: never lose the rest of the stack over it

    # Structure
    trend = getattr(state, 'trend', 'NEUTRAL')
    structs = getattr(state, 'structures', None)
    if fixes and structs and getattr(state, 'latest_break_by_time', False):
        from .smc_engine import latest_break
        last_event = latest_break(state).structure_type          # the latest break by candle time
    else:
        last_event = structs[-1].structure_type if structs else None

    # Confluence score (context only). Infer side from the plan/zone if not given.
    if side is None:
        plan = getattr(getattr(state, 'opportunity', None), 'trade', None) or {}
        side = plan.get('side')
    vp_support = 0.5
    if vp:
        if side == 'LONG':
            vp_support = 1.0 if price <= vp['val'] else (0.6 if price <= vp['poc'] else 0.2)
        elif side == 'SHORT':
            vp_support = 1.0 if price >= vp['vah'] else (0.6 if price >= vp['poc'] else 0.2)
    opp = getattr(state, 'opportunity', None)
    sig = {
        'side': side,
        'zone_strength': 0.8 if (opp and opp.zone and opp.zone.zone_type in ('DISCOUNT', 'PREMIUM')) else 0.3,
        'ob_strength': 0.8 if (opp and opp.trade and opp.trade.get('in_fresh_ob')) else 0.0,
        # price inside an unfilled fair value gap of the trade's direction (it was a constant 0: audit S-B6)
        'fvg_strength': 0.8 if fixes and side in ('LONG', 'SHORT') and any(
            (not g.filled) and g.bias == ('BULLISH' if side == 'LONG' else 'BEARISH') and g.low <= price <= g.high
            for g in (getattr(state, 'fair_value_gaps', None) or [])) else 0.0,
        'structure': 1 if trend == ('BULLISH' if side == 'LONG' else 'BEARISH') else 0,
        'rvol': rvolc,
        'rsi': rsi,
        'vp_support': vp_support,
    }
    cs = confluence.confluence_score(sig)

    return {
        'rsi': rsi,
        'pivots': pivots,
        'vp': vp,
        'rvol_cum': rvolc,
        'trend': trend,
        'structure_event': last_event,
        'score': cs['score'],
        'components': cs['components'],
    }
