"""Resume a live session after a restart (Scanner Architecture v2 - P2, the boot cutover).

A restart used to wipe the engine: every stock that had already signalled was parked as SESSION_CONSUMED
and the rest started again from nothing. This module instead RE-RUNS the session so far, so the engine
comes back in the state it was in.

It does not invent a second way of driving the engine. The live service has exactly three inputs, and all
three are on disk:

  1. every websocket tick                       -> the tick log (radar/tickstore.py)
  2. the one-second "bar has closed" timer      -> derived from the ticks' own clock
  3. the official FYERS candles, as ingested    -> the session's candle journal (SessionJournal.candle)

`resume_session` feeds those three back through the SAME code the live path uses - `engine.update_tick`,
the `LiveCandleBuilder` (provisional bars), and the reconcile loop's own rule for an official candle - on a
virtual clock that follows the ticks. Ticks alone are not enough: a bar built from ticks is an estimate
(the opening range built that way differed from the official one by up to 0.5% on 2026-12-11), and the
engine deliberately takes its opening range and its confirmations from the official candles.

Nothing is announced while replaying: signals are not re-sent or re-journalled, and afterwards every
signal keeps its ORIGINAL time, so the order engine's and the alerts' freshness rules treat an old signal
as old. After a real restart the candle builder used for the replay is discarded (see `after_crash`).

OFF by default (RADAR_REPLAY_RESTORE=1 turns it on); on any failure the caller falls back to the old
restore. Verified by tests/test_resume.py: the resumed engine is exactly where the live one was when the
ticks stop, and with no downtime, carrying on is the same as never having stopped.
"""
from __future__ import annotations

import csv
import heapq
from datetime import datetime, timedelta

from .models import Candle
from .utils import IST, market_dt

# How long after a bar closes the official candle is taken to have arrived when the journal does not say
# (journals written before the `ingested_at_ist` column existed). The live loop waits for the history
# grace period and then a request, so this is "promptly", which is what happens on a healthy day.
FALLBACK_INGEST_DELAY = timedelta(seconds=15)
# The reconcile loop's own constant: an official candle first seen this long after its bar closed, for a
# bar the live feed never produced, is stored for continuity but not evaluated (no late historical signal).
OLD_BAR_SECONDS = 105


def read_journal_candles(path, symbols, day, bar_minutes: int, upto: datetime) -> list:
    """The official candles in a session's candle journal as [(ingested_at, symbol, Candle)], oldest first.

    Rows for another day, an unknown symbol, an unfinished bar or with bad numbers are dropped - the same
    checks the old restore applies. `ingested_at` is when the live loop took the candle in; journals from
    before that column existed fall back to shortly after the bar closed."""
    out = []
    delta = timedelta(minutes=bar_minutes)
    try:
        fh = open(path, newline='', encoding='utf-8')
    except OSError:
        return out
    with fh:
        for row in csv.DictReader(fh):
            try:
                symbol = row['symbol']
                if symbol not in symbols:
                    continue
                at = datetime.fromisoformat(row['bar_start_ist']).astimezone(IST)
                if at.date() != day or at + delta > upto:
                    continue
                candle = Candle(at, float(row['open']), float(row['high']), float(row['low']),
                                float(row['close']), int(float(row['volume'])))
                if min(candle.open, candle.high, candle.low, candle.close) <= 0 or candle.volume < 0:
                    continue
                raw = row.get('ingested_at_ist')
                if not raw and row.get(None):          # a row longer than an older file's header
                    raw = row[None][0]
                ingested = None
                if raw:
                    try:
                        ingested = datetime.fromisoformat(raw).astimezone(IST)
                    except ValueError:
                        ingested = None
                if ingested is None or ingested < at + delta:
                    ingested = at + delta + FALLBACK_INGEST_DELAY
                if ingested > upto:
                    continue
                out.append((ingested, symbol, candle))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
    out.sort(key=lambda x: (x[0], x[1], x[2].at))
    return out


def resume_session(engine, smc_engine, journal, tick_root, now: datetime, builder, config: dict,
                   store=None, on_bar=None, smc_every_tick: bool = False, checkpoints=None,
                   after_crash: bool = False, ticks_until: datetime | None = None,
                   start_after: datetime | None = None, officials: list | None = None) -> dict:
    """Bring `engine` (and `smc_engine`) to the state the live session had reached at `now`.

    `builder` is the LiveCandleBuilder the live feed will go on using; it is fed here so it comes out
    holding the bar in progress. `on_bar(symbol, candle, observed_at)` is what a completed provisional bar
    does - by default exactly what the live service does with one.

    The SMC engine re-scores its whole opportunity on every tick, which over a day's five million ticks
    takes many minutes - and a restart must be quick. Its state only DEPENDS on the path through two
    things: completed candles (all fed) and which price levels have been touched (order-block mitigation).
    A level is first touched by a tick that extends the bar's high or low, so by default only those ticks,
    each bar's first tick and each stock's final tick are passed to it. `smc_every_tick=True` feeds all of
    them (used to check the short cut gives the same result).

    `checkpoints`: [(moment, callback)] - each callback is called once, when the replay has reached that
    moment (used by the fidelity gate to compare against every live snapshot in a single pass).

    `after_crash=True` is the real restart. The process was down from the last logged tick until `now`, and
    nothing can be known about that gap, so the replay stops where the ticks stop:
      * it runs exactly to the last logged tick - not to `now`, which would close the bar that was in
        progress at the crash as though it were complete, on ticks that end part-way through it;
      * a bar that HAD fully closed by then but was still inside the timer's grace period is emitted (its
        ticks are all there, and nothing else would ever emit it);
      * for a stock waiting for its retest, the bars of the gap are marked as still to be reconciled, so the
        live loop takes their official candles in properly - a close back inside the range during the
        downtime must still fail the setup - instead of merely filing them as old;
      * `builder` must then be thrown away: its bar in progress has a hole in it and its running volume
        total is from before the gap. The live feed starts a fresh one, which under-counts its first bar
        and so fails closed.
    Without it (the gate, the tests) the replay runs to `now` exactly as the live service would have.

    `start_after` / `officials` (rehearsals and tests only): carry ON from an engine that is already at
    `start_after` - only later ticks and candles are fed - and take the official candles from the given
    [(arrived_at, symbol, Candle)] list, not the journal. Together they model the live feed taking over.

    `ticks_until`: ignore logged ticks after this moment. The tick log is shared by every scanner process
    on the machine; if another one kept logging while this one was down, "the last logged tick" would be
    its, not ours. The caller passes the moment this scanner was last known to be alive.

    Returns counts for the log. Raises on anything unexpected; the caller must then fall back."""
    from .tickstore import read_ticks

    day = engine.session
    bar_delta = timedelta(minutes=engine.bar_minutes)
    grace = float(config.get('history_confirmation_grace_seconds', 12) or 0)
    or_start = market_dt(day, config['open_range_start'])
    or_end = or_start + timedelta(minutes=engine.or_minutes)
    symbols = set(engine.states)

    if on_bar is None:
        def on_bar(sym, candle, observed):
            engine.ingest_live_bar(sym, candle, observed_at=observed)
            if smc_engine is not None:
                smc_engine.process_candle(sym, candle)

    clock = {'now': None}
    saved_on_bar, saved_on_signal = builder.on_bar, engine.on_signal
    builder.on_bar = lambda sym, candle: on_bar(sym, candle, clock['now'])
    engine.on_signal = None                             # replaying announces nothing

    official = (sorted(officials, key=lambda x: (x[0], x[1], x[2].at)) if officials is not None
                else read_journal_candles(journal.candles_path, symbols, day, engine.bar_minutes, now))
    if start_after is not None:
        official = [o for o in official if o[0] > start_after]
    heap = [(ing, i, sym, c) for i, (ing, sym, c) in enumerate(official)]
    heapq.heapify(heap)
    seq = len(heap)
    stats = {'ticks': 0, 'official': len(official), 'official_ingested': 0, 'official_stored': 0,
             'deferred': 0, 'provisional_bars': 0}

    def take_official(ingested, sym, candle):
        """What the reconcile loop does with one official candle at the moment it arrives."""
        nonlocal seq
        ts = int(candle.at.timestamp())
        is_prov = engine.is_provisional(sym, ts)
        in_or = or_start <= candle.at < or_end
        if (candle.at + bar_delta < ingested - timedelta(seconds=OLD_BAR_SECONDS)
                and not in_or and not is_prov):
            with engine.lock:
                engine.states[sym].completed.setdefault(ts, candle)
            stats['official_stored'] += 1
            return
        engine.ingest_closed_bar(sym, candle, observed_at=ingested)
        stats['official_ingested'] += 1
        if engine.is_provisional(sym, ts):
            # Deferred (the stock had gone quiet): the live loop looks at the stock again once its next
            # bar has completed, and takes this candle in then.
            nxt = market_dt(day, '09:15')
            while nxt <= ingested:
                nxt += bar_delta
            retry = nxt + timedelta(seconds=grace + 3)
            if retry <= retry_until[0]:
                seq += 1
                heapq.heappush(heap, (retry, seq, sym, candle))
                stats['deferred'] += 1

    last_flush = None
    retry_until = [now]
    smc_range: dict = {}        # symbol -> [bar slot, high, low] of the ticks seen so far in its bar
    smc_last: dict = {}         # symbol -> (tick, already passed to the SMC engine?)

    def advance(to: datetime):
        """Move the virtual clock: close bars whose window has passed (the live one-second timer) and take
        in every official candle that had arrived by then."""
        nonlocal last_flush
        if clock['now'] is not None and to <= clock['now']:
            return
        # Step through the seconds in between only where something is due, in time order.
        while heap and heap[0][0] <= to:
            due = heap[0][0]
            if last_flush is None or due - last_flush >= timedelta(seconds=1):
                clock['now'] = due
                stats['provisional_bars'] += len(builder.flush_completed(due, grace_seconds=grace))
                last_flush = due
            ingested, _, sym, candle = heapq.heappop(heap)
            clock['now'] = max(clock['now'] or ingested, ingested)
            take_official(ingested, sym, candle)
        clock['now'] = to
        if last_flush is None or to - last_flush >= timedelta(seconds=1):
            stats['provisional_bars'] += len(builder.flush_completed(to, grace_seconds=grace))
            last_flush = to

    marks = sorted(((m, i, cb) for i, (m, cb) in enumerate(checkpoints or []) if m <= now),
                   key=lambda x: (x[0], x[1]))

    def reach_marks(upto: datetime):
        while marks and marks[0][0] <= upto:
            moment, _, cb = marks.pop(0)
            # Strictly BEFORE the moment: a live snapshot is taken at the top of a reconcile pass, and the
            # candles fetched in that same pass are journalled with the same timestamp - after it.
            advance(moment - timedelta(microseconds=1))
            cb(moment)

    try:
        for t in read_ticks(tick_root, str(day), store=store):
            if t.symbol not in symbols or t.time > now or t.time.date() != day:
                continue
            if ticks_until is not None and t.time > ticks_until:
                continue
            if start_after is not None and t.time <= start_after:
                continue
            if marks and marks[0][0] < t.time:
                reach_marks(t.time - timedelta(microseconds=1))
            advance(t.time)
            vnow = clock['now']
            engine.update_tick(t, received_at=vnow)
            if smc_engine is not None:
                slot = int(t.time.timestamp()) // (engine.bar_minutes * 60)
                r = smc_range.get(t.symbol)
                fed = smc_every_tick
                if r is None or r[0] != slot:
                    smc_range[t.symbol] = [slot, t.price, t.price]; fed = True
                elif t.price > r[1]:
                    r[1] = t.price; fed = True
                elif t.price < r[2]:
                    r[2] = t.price; fed = True
                if fed:
                    smc_engine.process_tick(t.symbol, t)
                    stats['smc_ticks'] = stats.get('smc_ticks', 0) + 1
                smc_last[t.symbol] = (t, fed)
            if builder.add_tick(t) is not None:
                stats['provisional_bars'] += 1
            stats['ticks'] += 1
        reach_marks(now)
        if not after_crash:
            advance(now)
        else:
            crash = clock['now']                        # the last logged tick: when the process stopped
            stats['last_tick'] = crash.isoformat() if crash else None
            retry_until[0] = crash or now               # nothing is "retried" during the downtime
            while heap:                                 # journalled candles all arrived before the crash
                ingested, _, sym, candle = heapq.heappop(heap)
                if crash is not None and ingested > crash + timedelta(seconds=OLD_BAR_SECONDS):
                    continue                            # a deferral retry that would fall in the downtime
                clock['now'] = max(clock['now'] or ingested, ingested)
                take_official(ingested, sym, candle)
            if crash is not None:
                clock['now'] = max(clock['now'], crash)
                stats['provisional_bars'] += len(builder.flush_completed(crash, grace_seconds=0))
                stats['gap_slots'] = _mark_gap_for_reconcile(engine, crash, now)
        if smc_engine is not None:                      # leave each stock at its latest price
            for sym, (t, fed) in smc_last.items():
                if not fed:
                    smc_engine.process_tick(sym, t)
    finally:
        builder.on_bar = saved_on_bar
        engine.on_signal = saved_on_signal

    # Every signal keeps its own time: nothing became true "just now" because the process restarted.
    with engine.lock:
        for st in engine.states.values():
            if st.last_signal_time is not None:
                st.state_changed_at = st.last_signal_time
        stats['events_replayed'] = len(engine.events)
    return stats


def _mark_gap_for_reconcile(engine, crash: datetime, now: datetime, include_open: bool = False) -> int:
    """For every stock whose setup is still open, mark the bars it has no candle for - from the one in
    progress at the crash up to `now` - as awaiting reconciliation. The live loop then fetches their
    official candles and runs them through the normal path, in order, instead of filing them unseen:
      * a stock that had not broken out yet: a breakout that happened DURING the downtime is confirmed
        from its official candle (a breakout places no trade - the trade is the retest - so recognising
        it a few minutes late costs nothing, and the retest that follows is then tradeable as usual);
      * a stock waiting for its retest: a close back inside the range still fails the setup, and a retest
        first seen more than five minutes late can never become tradeable.
    Stocks whose setup is over for the day (failed, expired, retracted, already retest-ready) need nothing.

    `include_open` also marks the bar still in progress at `now`. The caller uses it AFTER the replay, on
    the real clock: the replay takes minutes, and a bar that closes while it runs is as unseen as any
    other gap bar. Safe to call more than once."""
    delta = timedelta(minutes=engine.bar_minutes)
    step = int(delta.total_seconds())
    first = int(crash.timestamp()) // step * step
    marked = 0
    with engine.lock:
        for st in engine.states.values():
            if st.opening is None or st.state in _SETUP_OVER:
                continue
            ts = first
            while True:
                start = datetime.fromtimestamp(ts, IST)
                if start + delta > now and not (include_open and start <= now):
                    break
                if ts not in st.completed and ts not in st.gap_ts:
                    st.provisional_ts.add(ts)
                    st.gap_ts.add(ts)                   # tells the engine these are restart-gap bars
                    marked += 1
                ts += step
    return marked


# States in which nothing more can happen to a stock's ORB setup today.
_SETUP_OVER = frozenset({'RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED', 'SESSION_CONSUMED', 'SESSION_CLOSED',
                         'FILTERED', 'HALTED'})

# Signals that mean a stock's setup for the day has started (the old restore parks exactly these).
STARTED_STATES = ('CONFIRMED', 'RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED')


def load_event_history(engine, journal, now: datetime) -> tuple:
    """(today's signals exactly as they were announced, the stocks whose setup had started).

    Both come from running the old restore on a scratch engine, which also - usefully - fills the
    journal's "already written" markers, so resumed candles and anchors are not written twice."""
    from .engine import RadarEngine
    from .service import restore_today_from_local_logs
    scratch = RadarEngine([st.info for st in engine.states.values()], engine.config, engine.session)
    restore_today_from_local_logs(scratch, journal, now)
    started = {sym for sym, st in scratch.states.items() if st.state == 'SESSION_CONSUMED'}
    return list(scratch.events), started


def park_unreflected(engine, started: set) -> list:
    """Safety net after a resume. The signals journal is the record of what was ANNOUNCED. If it says a
    stock's setup had started today but the resumed engine shows no trace of it - the replay ended earlier
    than the real session did, or diverged for any other reason - the stock is parked for the day, exactly
    as the old restore would have: better no further signal than a second breakout alert on a stock that
    already had one. Returns the parked symbols."""
    parked = []
    with engine.lock:
        for sym in sorted(started):
            st = engine.states.get(sym)
            if st is None:
                continue
            reflected = (st.confirmed_at is not None
                         or st.state in ('RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED',
                                         'SESSION_CONSUMED'))
            if not reflected:
                st.state = 'SESSION_CONSUMED'
                st.score = 0
                st.entry = st.stop = st.target = st.net_rr = None
                st.reason = ('Earlier ORB signal recorded today that the restart could not reconstruct. '
                             'No duplicate trade alerts after restart.')
                parked.append(sym)
    return parked
