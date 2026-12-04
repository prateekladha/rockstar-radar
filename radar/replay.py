"""Replay-to-now (Scanner Architecture v2 — P2).

Rebuild engine state by REPLAYING stored ticks instead of re-fetching history from FYERS. The engine is
a deterministic function of its bar sequence — sim-mode injects time (`engine.py:116`) and all signal
logic keys off the bar's own timestamp — so replaying the same bars reproduces the same state. A restart
or mid-session deploy therefore **resumes** instead of resetting (the whole point of v2).

Replay drives the engine's authoritative `ingest_closed_bar` path with bars derived from the stored
ticks (`tickstore.derive_bars`), newest last, in global time order so cross-symbol ordering matches live.

VERIFICATION — the fidelity gate — runs only against a LIVE session's captured ticks: replay a completed
session and diff the best state reached per symbol against that day's `SignalLog`. Promote replay to the
primary boot path (RADAR_REPLAY_RESTORE=1) only when the diff is clean. OFF by default.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from .models import Tick
from .tickstore import derive_bars

# Best-state-reached priority (mirrors the live journaling priority). Used by the fidelity diff: the
# SignalLog records the best state a symbol reached, so replay tracks the same for an apples-to-apples
# comparison — not the instantaneous end-of-replay state.
STATE_PRIORITY = {
    'WATCH': 1, 'READY': 2, 'BREAKOUT_PENDING': 3, 'CONFIRMED': 4, 'RETEST_READY': 5,
}


def replay_to_engine(engine, smc_engine, ticks_by_symbol: dict[str, list[Tick]], interval: int,
                     until: Optional[datetime] = None) -> dict:
    """Replay stored ticks into a fresh engine. Derives bars per symbol, feeds them via the authoritative
    `ingest_closed_bar` in global time order (observed_at = bar close), optionally capped at `until`
    (replay-to-now). Returns {'bars': n, 'best_state': {symbol: best state reached}}. Deterministic."""
    events = []
    for symbol, ticks in ticks_by_symbol.items():
        for candle in derive_bars(ticks, interval):
            bar_end = candle.at + timedelta(minutes=interval)   # the bar was observed when it closed
            if until is not None and bar_end > until:
                continue
            events.append((bar_end, symbol, candle))
    return _feed_events(engine, smc_engine, events)


def replay_stream(engine, smc_engine, root, day: str, interval: int,
                  until: Optional[datetime] = None, store=None) -> dict:
    """MEMORY-BOUNDED replay (the boot + fidelity path): derive bars by streaming the tick log once
    (`tickstore.stream_bars`) instead of loading all ticks into RAM, then feed them exactly like
    `replay_to_engine`. The derived bars are the only thing held (~100 symbols × ~75 bars), so this fits
    the scanner's 1.5Gi pod where the batch path OOMs on a full session's ~5M ticks. Same result."""
    from .tickstore import stream_bars
    events = []
    for symbol, candle in stream_bars(root, day, interval, store=store):
        bar_end = candle.at + timedelta(minutes=interval)
        if until is not None and bar_end > until:
            continue
        events.append((bar_end, symbol, candle))
    return _feed_events(engine, smc_engine, events)


def _feed_events(engine, smc_engine, events: list) -> dict:
    """Feed derived bars via the authoritative `ingest_closed_bar` in global time order (observed_at = bar
    close); track the best state reached per symbol (for the fidelity diff). Deterministic."""
    events.sort(key=lambda e: (e[0], e[1]))
    best: dict[str, str] = {}
    for bar_end, symbol, candle in events:
        engine.ingest_closed_bar(symbol, candle, observed_at=bar_end)
        if smc_engine is not None:
            try:
                smc_engine.process_candle(symbol, candle)
            except Exception:
                pass
        st = engine.states.get(symbol)
        if st is not None:
            pr = STATE_PRIORITY.get(st.state, 0)
            if pr and pr > STATE_PRIORITY.get(best.get(symbol, ''), 0):
                best[symbol] = st.state
    return {'bars': len(events), 'best_state': best}


def load_ticks_by_symbol(root, day: str, store=None) -> dict[str, list[Tick]]:
    """Group a day's stored ticks by symbol (replay input)."""
    from .tickstore import read_ticks
    out: dict[str, list[Tick]] = {}
    for t in read_ticks(root, day, store=store):
        out.setdefault(t.symbol, []).append(t)
    return out


def fidelity_diff(replay_best: dict[str, str], signal_log_states: dict[str, str]) -> dict:
    """Compare the best state reached per symbol from REPLAY against the live SignalLog for the same day.
    Clean diff (no `mismatched`/`only_*`) ⇒ replay reproduces reality → safe to make replay primary.

    `signal_log_states`: {symbol -> best state} from that day's SignalLog.
    Returns a structured report."""
    syms = set(replay_best) | set(signal_log_states)
    matched, mismatched, only_replay, only_live = [], [], [], []
    for s in sorted(syms):
        r, l = replay_best.get(s), signal_log_states.get(s)
        if r is not None and l is not None:
            (matched if r == l else mismatched).append({'symbol': s, 'replay': r, 'live': l})
        elif r is not None:
            only_replay.append({'symbol': s, 'replay': r})
        else:
            only_live.append({'symbol': s, 'live': l})
    total = len(matched) + len(mismatched)
    return {
        'clean': not (mismatched or only_replay or only_live),
        'match_ratio': (len(matched) / total) if total else 1.0,
        'matched': len(matched), 'mismatched': mismatched,
        'only_replay': only_replay, 'only_live': only_live,
    }
