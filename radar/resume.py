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
import time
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
# How often (in ticks) the replay asks its `guard` whether it may go on (time / memory budget).
GUARD_EVERY_TICKS = 20_000
# ...and at least this often in seconds of replay, whatever the ticks are (another scanner's ticks in the shared
# log, a burst of official candles): memory can grow between two tick-count checks.
GUARD_EVERY_SECONDS = 2.0


class ResumeBudgetExceeded(RuntimeError):
    """The replay ran past its time or memory budget. Raised from inside `resume_session`; the caller treats
    it like any other failure and falls back to the old restore."""


def make_guard(max_seconds: float | None = None, max_rss_growth_mb: float | None = None,
               clock=None, rss_mb=None, max_pod_fraction: float | None = 0.85, pod_mb=None):
    """A `guard` for resume_session: raises ResumeBudgetExceeded once the replay has run longer than
    `max_seconds` or the process has grown by more than `max_rss_growth_mb` since the guard was made.
    Either limit may be None (off). Memory is read from /proc (Linux); where it cannot be read, only the
    time limit applies.

    `max_pod_fraction`: the memory limit is the POD's (cgroup), shared by every scanner process and the server,
    so the replay also stops once the pod's cgroup is above this fraction of its limit (`pod_memory_mb`;
    skipped where the cgroup cannot be read or has no limit)."""
    import time
    clock = clock or time.monotonic
    rss_mb = rss_mb or current_rss_mb
    pod_mb = pod_mb or pod_memory_mb
    t0 = clock()
    base = rss_mb()

    def guard(where: str = '') -> None:
        if max_seconds is not None and clock() - t0 > max_seconds:
            raise ResumeBudgetExceeded(f'resume took longer than {max_seconds:.0f}s ({where})')
        if max_rss_growth_mb is not None and base is not None:
            now = rss_mb()
            if now is not None and now - base > max_rss_growth_mb:
                raise ResumeBudgetExceeded(f'resume grew the process by {now - base:.0f} MB, over '
                                           f'{max_rss_growth_mb:.0f} MB ({where})')
        if max_pod_fraction is not None:
            pod = pod_mb()
            if pod is not None and pod[0] > max_pod_fraction * pod[1]:
                raise ResumeBudgetExceeded(f'pod memory {pod[0]:.0f} of {pod[1]:.0f} MB, over '
                                           f'{max_pod_fraction:.0%} ({where})')
    return guard


def pod_memory_mb(root: str = '/sys/fs/cgroup'):
    """(used MB, limit MB) of this container's memory cgroup - v2 (memory.current / memory.max) or v1
    (memory/memory.usage_in_bytes / memory.limit_in_bytes) - or None when unreadable or unlimited.

    "Used" is the WORKING SET, as the kubelet counts it: usage minus inactive page cache (memory.stat
    inactive_file / total_inactive_file). Reading the ~500 MB tick log fills the page cache, which the kernel
    reclaims before any OOM kill; counting it would stop healthy resumes."""
    import os
    mb = 1024 * 1024
    for cur, lim, stat, key in (('memory.current', 'memory.max', 'memory.stat', 'inactive_file'),
                                (os.path.join('memory', 'memory.usage_in_bytes'),
                                 os.path.join('memory', 'memory.limit_in_bytes'),
                                 os.path.join('memory', 'memory.stat'), 'total_inactive_file')):
        try:
            with open(os.path.join(root, cur)) as fh:
                used = int(fh.read().strip())
            with open(os.path.join(root, lim)) as fh:
                raw = fh.read().strip()
        except (OSError, ValueError):
            continue
        if raw == 'max':
            return None
        try:
            limit = int(raw)
        except ValueError:
            return None
        if limit <= 0 or limit >= 1 << 60:          # v1 reports "unlimited" as a huge number
            return None
        try:
            with open(os.path.join(root, stat)) as fh:
                for line in fh:
                    k, _, v = line.partition(' ')
                    if k == key:
                        used = max(0, used - int(v))
                        break
        except (OSError, ValueError):
            pass
        return used / mb, limit / mb
    return None


def current_rss_mb():
    """Resident memory of this process in MB, or None where /proc is not available."""
    try:
        with open('/proc/self/statm') as fh:
            pages = int(fh.read().split()[1])
        import os
        return pages * os.sysconf('SC_PAGE_SIZE') / (1024 * 1024)
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def _mute_hooks(obj) -> dict:
    """Silence every callback hook on an engine (`on_signal` and any other `on_*` attribute that holds a
    callable) for the duration of a replay, and return what was there so it can be put back. Generic on
    purpose: an engine that grows a new hook (a decision recorder, an alert callback) must not fire it for
    events that are only being re-lived. `smc_provider` and other non-`on_` attributes are left alone - they
    are read-only lookups the replay needs."""
    saved = {}
    if obj is None:
        return saved
    for name, value in list(vars(obj).items()):
        if name.startswith('on_') and callable(value):
            saved[name] = value
            setattr(obj, name, None)
    return saved


def _restore_hooks(obj, saved: dict) -> None:
    for name, value in saved.items():
        setattr(obj, name, value)


def smc_save(smc_engine):
    """What the SMC engine holds before a resume, so a resume that fails can put it back (the ORB engine is
    reset by the caller; the SMC engine has no reset and would otherwise keep half-replayed candles, order
    blocks and structure trackers). A deep copy of every symbol's state - generic, so new state fields
    (the LuxAlgo trackers, the incremental-structure anchor) come back too. If the state cannot be copied,
    only each symbol's candle buffer is kept (see smc_restore). None when there is no SMC engine."""
    if smc_engine is None:
        return None
    import copy
    with smc_engine.lock:
        try:
            return ('states', copy.deepcopy(smc_engine.states))
        except Exception:
            return ('candles', {sym: list(getattr(st, 'candles', []) or []) for sym, st in smc_engine.states.items()})


def smc_restore(smc_engine, saved) -> None:
    """Put back what smc_save took."""
    if smc_engine is None or saved is None:
        return
    kind, data = saved
    with smc_engine.lock:
        if kind == 'states':
            smc_engine.states = data
        else:       # second best: reload each symbol's pre-resume candles (re-runs its analysis)
            for sym, candles in data.items():
                if sym in smc_engine.states:
                    smc_engine.load_historical_candles(sym, candles)


def read_journal_candles(path, symbols, day, bar_minutes: int, upto: datetime) -> list:
    """The official candles in a session's candle journal as [(ingested_at, symbol, Candle)], oldest first.

    Rows for another day, an unknown symbol, an unfinished bar or with bad numbers are dropped - the same
    checks the old restore applies. `ingested_at` is when the live loop took the candle in; journals from
    before that column existed fall back to shortly after the bar closed."""
    out = []
    delta = timedelta(minutes=bar_minutes)
    try:
        fh = open(path, newline='', encoding='utf-8', errors='replace')   # a bad byte spoils one row, not the boot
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
                   start_after: datetime | None = None, officials: list | None = None,
                   guard=None) -> dict:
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

    `guard(where)`: called every GUARD_EVERY_TICKS ticks, at least every GUARD_EVERY_SECONDS, and at the end; it raises to abort the replay (time /
    memory budget, see `make_guard`). The engines are then half-replayed: the caller must throw them away.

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
    saved_on_bar = builder.on_bar
    # Replaying announces nothing: on_signal and any other hook either engine has (see _mute_hooks). Muted
    # INSIDE the try below, so whatever fails from here on, the hooks are put back.
    muted, muted_smc = {}, {}
    try:
        muted = _mute_hooks(engine)
        muted_smc = _mute_hooks(smc_engine)
        builder.on_bar = lambda sym, candle: on_bar(sym, candle, clock['now'])
        official = (sorted(officials, key=lambda x: (x[0], x[1], x[2].at)) if officials is not None
                    else read_journal_candles(journal.candles_path, symbols, day, engine.bar_minutes, now))
    except BaseException:
        builder.on_bar = saved_on_bar
        _restore_hooks(engine, muted)
        _restore_hooks(smc_engine, muted_smc)
        raise
    if start_after is not None:
        official = [o for o in official if o[0] > start_after]
    heap = [(ing, i, sym, c) for i, (ing, sym, c) in enumerate(official)]
    heapq.heapify(heap)
    seq = len(heap)
    smc_official_on = bool(config.get('smc_reconcile_official', True))
    stats = {'ticks': 0, 'official': len(official), 'official_ingested': 0, 'official_stored': 0,
             'deferred': 0, 'provisional_bars': 0}

    def smc_official(sym, candle):
        """The live reconcile loop also corrects SMC's live-built copy of every official candle it fetches
        (radar.service reconcile_history on_official_bars -> SMCEngine.reconcile_official, key
        smc_reconcile_official, default on). The replay does the same, so a resumed SMC has the official bars
        (and the RVOL volume bookkeeping that goes with them) the live one had. Best-effort, as live."""
        fix = getattr(smc_engine, 'reconcile_official', None) if smc_official_on else None
        if fix is None:
            return
        try:
            fix(sym, [candle])
        except Exception as e:
            print(f'[resume] SMC official-candle correction skipped for {sym}: {type(e).__name__}: {e}')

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
            smc_official(sym, candle)
            return
        engine.ingest_closed_bar(sym, candle, observed_at=ingested)
        stats['official_ingested'] += 1
        smc_official(sym, candle)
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
            guard_on_clock('official candles')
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

    last_guard = [time.monotonic()]

    def guard_on_clock(where) -> None:
        """Ask the guard again once GUARD_EVERY_SECONDS have passed since it was last asked."""
        if guard is not None and time.monotonic() - last_guard[0] >= GUARD_EVERY_SECONDS:
            last_guard[0] = time.monotonic()
            guard(where() if callable(where) else where)

    try:
        for t in read_ticks(tick_root, str(day), store=store):
            guard_on_clock(lambda: f"{stats['ticks']} ticks, at {t.time.strftime('%H:%M:%S')}")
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
            if guard is not None and stats['ticks'] % GUARD_EVERY_TICKS == 0:
                last_guard[0] = time.monotonic()
                guard(f"{stats['ticks']} ticks, at {t.time.strftime('%H:%M:%S')}")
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
                guard_on_clock('official candles after the last tick')
            if crash is not None:
                clock['now'] = max(clock['now'], crash)
                stats['provisional_bars'] += len(builder.flush_completed(crash, grace_seconds=0))
                stats['gap_slots'] = _mark_gap_for_reconcile(engine, crash, now)
        if smc_engine is not None:                      # leave each stock at its latest price
            for sym, (t, fed) in smc_last.items():
                if not fed:
                    smc_engine.process_tick(sym, t)
        if guard is not None:
            guard('end of replay')
    finally:
        builder.on_bar = saved_on_bar
        _restore_hooks(engine, muted)
        _restore_hooks(smc_engine, muted_smc)

    # Every signal keeps its own time: nothing became true "just now" because the process restarted.
    with engine.lock:
        for st in engine.states.values():
            if getattr(st, 'last_signal_time', None) is not None and hasattr(st, 'state_changed_at'):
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
      * a stock already RETEST_READY: the gap bars after its retest are judged like any later bar - a runaway
        or a close back through the stop during the downtime withdraws it (and with it the resting ORB limit).
    Stocks whose setup is over for the day (failed, expired, retracted, risk-failed) need nothing.

    `include_open` also marks the bar still in progress at `now`. The caller uses it AFTER the replay, on
    the real clock: the replay takes minutes, and a bar that closes while it runs is as unseen as any
    other gap bar. Safe to call more than once."""
    delta = timedelta(minutes=engine.bar_minutes)
    step = int(delta.total_seconds())
    first = int(crash.timestamp()) // step * step
    marked = 0
    with engine.lock:
        for st in engine.states.values():
            if getattr(st, 'opening', None) is None or st.state in _SETUP_OVER:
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


# States in which nothing more can happen to a stock's ORB setup today. A DENY-list on purpose: a state
# that is not listed (e.g. one the engine gains later) gets its restart-gap bars reconciled - the safe side
# (a few extra history fetches, capped per stock by the reconcile loop) rather than skipping the check
# that a close back inside the range during the downtime still fails the setup. Add a new terminal state
# here when the engine gains one.
# RETEST_READY is NOT here: a standing retest is still judged against every bar after it (runaway -> EXPIRED, a
# close back through the stop -> RETRACTED, engine `_standing_retest_bar`), and the order engine withdraws its resting
# ORB limit when that happens - so the bars it missed while the scanner was down must be judged too.
_SETUP_OVER = frozenset({'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED', 'SESSION_CONSUMED', 'SESSION_CLOSED',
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
