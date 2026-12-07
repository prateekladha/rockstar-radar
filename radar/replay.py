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
                  until: Optional[datetime] = None, store=None, on_step=None) -> dict:
    """MEMORY-BOUNDED, FAITHFUL replay (the boot + fidelity path). Streams the tick log ONCE and drives the
    engine the SAME way the live feed did — BOTH paths, interleaved in per-symbol time order:
      • every tick → `update_tick` (drives WATCH/READY/BREAKOUT_PENDING, the tick-path states);
      • each completed bar → `ingest_closed_bar` (drives CONFIRMED/RETEST), fed right before the first
        tick of the next slot, so a symbol's bar closes after its own ticks — exactly as live.
    Holds only ~100 per-symbol bar accumulators, never the ticks, so it fits the 1.5Gi pod where the batch
    path OOMs. Engine should be mode='REPLAY' (skips wall-clock/staleness so historical data replays).
    `best_state` tracks the highest state each symbol reached (for the fidelity diff)."""
    from .models import Candle, Tick
    from .tickstore import _bucket_volume, bar_start, read_ticks
    delta = timedelta(minutes=interval)
    accs: dict = {}          # symbol -> [slot, open, high, low, close, cum_end, first_dv, prev_cum]
    best: dict[str, str] = {}
    nbars = 0

    def _track(sym):
        st = engine.states.get(sym)
        if st is not None:
            pr = STATE_PRIORITY.get(st.state, 0)
            if pr and pr > STATE_PRIORITY.get(best.get(sym, ''), 0):
                best[sym] = st.state

    def _close_bar(sym, a):
        nonlocal nbars
        bar_end = a[0] + delta
        if until is not None and bar_end > until:
            return
        try:
            c = Candle(at=a[0], open=a[1], high=a[2], low=a[3], close=a[4],
                       volume=max(0, int(_bucket_volume(a[5], a[7], a[6]))))
        except (ValueError, TypeError):
            return
        engine.ingest_closed_bar(sym, c, observed_at=bar_end)
        if smc_engine is not None:
            try:
                smc_engine.process_candle(sym, c)
            except Exception:
                pass
        nbars += 1
        _track(sym)

    for t in read_ticks(root, day, store=store):
        if until is not None and t.time > until:
            break
        sl = bar_start(t.time, interval)
        a = accs.get(t.symbol)
        if a is None:
            accs[t.symbol] = [sl, t.price, t.price, t.price, t.price, t.daily_volume, t.daily_volume, None]
        elif sl == a[0]:
            a[2] = max(a[2], t.price); a[3] = min(a[3], t.price); a[4] = t.price; a[5] = t.daily_volume
        elif sl > a[0]:
            _close_bar(t.symbol, a)   # the prior slot closed before this tick → ingest it first
            accs[t.symbol] = [sl, t.price, t.price, t.price, t.price, t.daily_volume, t.daily_volume, a[5]]
        engine.update_tick(Tick(symbol=t.symbol, price=t.price, time=t.time,
                                daily_volume=t.daily_volume), received_at=t.time)
        # SMC opportunity is current-price-driven (OB-tap / sweep uses the latest tick), so it MUST see
        # every tick — exactly as live's on_tick does. Feeding SMC only process_candle (bar close) left
        # replay with the same close-only blind spot the OHLC backtest had: intrabar taps missed. Faithful
        # now for both engines; also makes the P2 fidelity gate SMC-accurate.
        if smc_engine is not None:
            try:
                smc_engine.process_tick(t.symbol, t)
            except Exception:
                pass
        _track(t.symbol)
        # Generic per-tick hook (default None keeps the fidelity/boot callers unchanged). The replay
        # backtest uses it to capture entries + manage stop/target exits at the real tick price, so the
        # engine state it reads is exactly what live saw at this instant.
        if on_step is not None:
            on_step(t.symbol, t.price, t.time)
    for sym, a in list(accs.items()):
        _close_bar(sym, a)
    return {'bars': nbars, 'best_state': best}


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
