"""Single source of truth for RVOL (relative volume) across the whole product.

Every strategy (ORB radar, SMC/confluence, the Debug tab) computes RVOL through THIS module,
parameterised by the user's settings (calculation mode + lookback length). Before this module the
product had two divergent metrics — per-bar RVOL in the ORB engine and cumulative RVOL-at-time in
SMC/confluence — so the same stock could read differently on different screens. Now there is one.

Two calculation modes on the `day` anchor are implemented (mean/median and week/month anchors are
intentionally not wired yet — the Settings UI only offers what this module supports):

- ``per_bar``   : a single bar's volume / the median same-clock-slot volume on prior sessions.
                  Spiky; good for "is THIS 5-minute bar unusually heavy".
- ``cumulative``: today's cumulative volume from the open up to a slot / the mean prior-session
                  cumulative volume at the same slot. Smooth; "is the DAY trading heavier than
                  normal so far" — the trader's "Relative Vol 1D cumulative". This is the default.

Baselines (the denominators) are precomputed once per session from prior-session candles into BOTH
per-slot dicts, so the live engine can evaluate either mode per bar with no raw-series storage.

What counts (both modes, every caller):
- only bars INSIDE the regular session, 09:15 <= bar start < 15:30 IST. FYERS history also returns 15:30 /
  15:35 bars on some days, and the live tick builder emits 09:00-09:10 bars carrying the pre-open auction
  volume (the tick `vol_traded_today` = sum of the official 5-minute bars + the pre-open volume, checked on
  the 2026-12-17 tick log); neither is in the other side of the ratio, so neither may be in either side;
- one bar per timestamp (a duplicated bar is counted once, the later copy wins);
- the baseline is the last `length` REGULAR prior sessions: a session that does not cover the regular day
  (first bar after 09:20 or last bar before 15:00 - a Muhurat hour, a half day, a late or truncated download) is
  skipped and the next older session is used instead, so "length 10" means ten real trading sessions.

Pure, stdlib-only. `cutoff` is exclusive (prior sessions only).
"""
from __future__ import annotations

import os
import statistics
import sys
from array import array
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from .models import Candle

VALID_MODES = ('cumulative', 'per_bar')
DEFAULT_MODE = 'cumulative'
DEFAULT_LENGTH = 10

# Minimum prior sessions before a baseline is trustworthy. Cumulative is stable with few sessions
# (it's one number per session); per-bar wants a denser same-slot sample to median over.
_MIN_SESSIONS = 2
_MIN_BAR_SAMPLES = 8
# Baseline schema version — bump to invalidate on-disk baseline caches when the format changes.
# 3: regular-session filter + 'length' / 'cutoff' / 'open' / 'step' keys (a cache built for another lookback or
#    day is never reused).
BASELINE_SCHEMA = 3

# The regular NSE cash session, minutes of the day (IST). A bar belongs to the session when it STARTS inside it.
SESSION_OPEN_MIN = 9 * 60 + 15
SESSION_CLOSE_MIN = 15 * 60 + 30
# A prior session is a regular one (usable in a baseline) when it covers the open and the close.
_REGULAR_FIRST_BY = SESSION_OPEN_MIN + 5
_REGULAR_LAST_FROM = SESSION_CLOSE_MIN - 30
# Cumulative RVOL is withheld (None) when today's bars have a hole longer than this many bar widths that no recorded
# "unbarred" volume covers (a restart not yet caught up): a sum with bars missing is understated, and a wrong number
# is worse than none. A hole of a bar or two with no volume record is a quiet stock (no trade, nothing missing).
_MAX_HOLE_BARS = 2


def _minute(at) -> int:
    return at.hour * 60 + at.minute


def in_session(at) -> bool:
    """True when a bar starting at `at` belongs to the regular session (09:15 <= start < 15:30)."""
    return SESSION_OPEN_MIN <= _minute(at) < SESSION_CLOSE_MIN


def session_bars(candles: list[Candle]) -> dict:
    """{date: [bars]} of the in-session bars, one bar per timestamp (the later copy wins), time-sorted."""
    by_ts: dict = {}
    for c in candles:
        if in_session(c.at):
            by_ts[c.at] = c
    by_day: dict = defaultdict(list)
    for at in sorted(by_ts):
        by_day[at.date()].append(by_ts[at])
    return by_day


def is_regular_session(bars: list[Candle]) -> bool:
    """A whole regular session: its bars cover the open and the close (not a Muhurat hour or a half day)."""
    return bool(bars) and _minute(bars[0].at) <= _REGULAR_FIRST_BY and _minute(bars[-1].at) >= _REGULAR_LAST_FROM


@dataclass(frozen=True)
class RvolConfig:
    """The user's RVOL calculation choice. `anchor` is 'day' for now (only one implemented)."""
    mode: str = DEFAULT_MODE
    length: int = DEFAULT_LENGTH
    anchor: str = 'day'

    @classmethod
    def from_config(cls, config: dict, mode: str | None = None) -> 'RvolConfig':
        """Build from the scanner config dict (keys `rvol_mode`, `rvol_length`).

        `mode` overrides `rvol_mode` for PER-STRATEGY RVOL: ORB passes `orb_rvol_mode` (per-bar — a
        breakout BAR's volume conviction) and SMC passes `smc_rvol_mode` (cumulative — the day's
        accumulation/distribution context). Falls back to the shared `rvol_mode` when not given.
        """
        mode = str(mode or config.get('rvol_mode', DEFAULT_MODE) or DEFAULT_MODE).lower()
        if mode not in VALID_MODES:
            mode = DEFAULT_MODE
        try:
            length = int(config.get('rvol_length', DEFAULT_LENGTH) or DEFAULT_LENGTH)
        except (TypeError, ValueError):
            length = DEFAULT_LENGTH
        return cls(mode=mode, length=max(1, min(100, length)), anchor='day')


def _prior_sessions(history: list[Candle], cutoff: date, length: int) -> list[list[Candle]]:
    """The last `length` REGULAR prior sessions (date < cutoff), each time-sorted, in-session bars only."""
    by_day = session_bars([c for c in history if c.at.date() < cutoff])
    days = [d for d in sorted(by_day) if is_regular_session(by_day[d])][-max(1, length):]
    return [by_day[d] for d in days]


def build_baseline(history: list[Candle], cutoff: date, length: int = DEFAULT_LENGTH) -> dict:
    """Precompute BOTH per-slot baselines from the last `length` prior sessions.

    Returns ``{'v': BASELINE_SCHEMA, 'sessions': n, 'length': length, 'cutoff': 'YYYY-MM-DD',
               'open': earliest first-bar minute, 'step': bar width in minutes,
               'bar': {HH:MM: median_bar_vol}, 'cum': {HH:MM: mean_cumulative_vol}}``.
    Either sub-dict may be empty when history is too thin for that mode; the caller decides whether
    the symbol is tradeable. Slot keys are 'HH:MM' and align across sessions.
    """
    sessions = _prior_sessions(history, cutoff, length)
    n = len(sessions)
    steps = [_minute(b.at) - _minute(a.at) for sess in sessions for a, b in zip(sess, sess[1:])]
    steps = [x for x in steps if x > 0]
    bar_slots: dict = defaultdict(list)   # slot -> [this-bar volume per session]
    cum_slots: dict = defaultdict(list)   # slot -> [cumulative-from-open volume per session]
    for sess in sessions:
        running = 0.0
        for c in sess:
            slot = c.at.strftime('%H:%M')
            vol = c.volume or 0.0
            if vol > 0:
                bar_slots[slot].append(vol)
            running += vol
            cum_slots[slot].append(running)
    bar: dict = {}
    cum: dict = {}
    if n >= _MIN_SESSIONS:
        bar = {k: statistics.median(v) for k, v in bar_slots.items()
               if len(v) >= min(_MIN_BAR_SAMPLES, n)}
        cum = {k: statistics.fmean(v) for k, v in cum_slots.items()
               if len(v) >= _MIN_SESSIONS}
    return {'v': BASELINE_SCHEMA, 'sessions': n, 'length': int(length), 'cutoff': cutoff.isoformat(),
            'open': min((_minute(s[0].at) for s in sessions), default=None),
            'step': min(steps) if steps else None, 'bar': bar, 'cum': cum}


def synthetic_baseline(per_slot: dict, sessions: int = DEFAULT_LENGTH) -> dict:
    """Wrap a flat {HH:MM: per-bar volume} baseline into the rich schema (for sim/demo feeds).

    `cum` is the running sum of `per_slot` in time order, so for a constant synthetic volume the
    cumulative-mode RVOL equals the per-bar RVOL — the practice feed stays calibrated either way.
    """
    bar = dict(per_slot)
    cum: dict = {}
    running = 0.0
    for slot in sorted(per_slot):
        running += per_slot[slot]
        cum[slot] = running
    return {'v': BASELINE_SCHEMA, 'sessions': sessions, 'bar': bar, 'cum': cum}


def baseline_has_data(baseline: Optional[dict], mode: str = DEFAULT_MODE) -> bool:
    """True when `baseline` can actually yield an RVOL for `mode` (non-empty relevant sub-dict)."""
    if not baseline:
        return False
    key = 'bar' if mode == 'per_bar' else 'cum'
    return bool(baseline.get(key))


def is_current_baseline(baseline: Optional[dict], length: Optional[int] = None) -> bool:
    """True when a baseline dict is in the current schema (used to invalidate stale caches) - and, with
    `length`, was built for that lookback (a baseline of 5 sessions is not a baseline of 10)."""
    if not baseline or baseline.get('v') != BASELINE_SCHEMA:
        return False
    return length is None or baseline.get('length') == int(length)


def baseline_fits(baseline: Optional[dict], cfg: 'RvolConfig', day) -> bool:
    """`baseline` was built for `day` (prior sessions only) with `cfg`'s lookback and has data for its mode."""
    return (is_current_baseline(baseline, cfg.length) and baseline.get('cutoff') == day.isoformat()
            and baseline_has_data(baseline, cfg.mode))


def today_complete(today: list[Candle], baseline: Optional[dict], covered=()) -> bool:
    """True when today's in-session bars (time-sorted, one per timestamp) start at the session open and have no
    hole longer than _MAX_HOLE_BARS bars - i.e. their volume sum is the day's volume so far. `covered`: bar starts
    whose preceding hole is accounted for by recorded unbarred volume (a feed outage: the tick builder knows the
    day's volume across it, radar.aggregator). An uncovered hole (a restart not yet caught up from the official
    candles, radar.service SmcCatchUp) makes the cumulative figure understated, so this is False."""
    if not today:
        return False
    base = baseline or {}
    opened = base.get('open')
    if opened is None:
        opened = SESSION_OPEN_MIN
    if _minute(today[0].at) > opened:
        return False
    step = base.get('step') or 1
    covered = set(covered or ())
    for a, b in zip(today, today[1:]):
        if (b.at - a.at).total_seconds() / 60 > step * (_MAX_HOLE_BARS + 1) and b.at not in covered:
            return False
    return True


def rvol_today(cfg: 'RvolConfig', baseline: Optional[dict], today_candles: list[Candle],
               unbarred=None) -> Optional[float]:
    """RVOL at today's latest in-session bar against a prebuilt baseline. `today_candles` may hold other days'
    bars too: only the newest date counts. `unbarred`: [(bar_start, volume)] traded during a feed outage and
    therefore in no bar (radar.aggregator): each counts toward the cumulative total from the bar it precedes on.
    Cumulative mode returns None while today's bars are incomplete (today_complete)."""
    by_day = session_bars(today_candles)
    if not by_day or not baseline:
        return None
    sess = by_day[max(by_day)]
    last = sess[-1]
    extra = [(at, v) for at, v in (unbarred or ()) if at.date() == last.at.date() and at <= last.at]
    if cfg.mode != 'per_bar' and not today_complete(sess, baseline, covered=[at for at, _v in extra]):
        return None
    return rvol_runtime(cfg, baseline, slot=last.at.strftime('%H:%M'),
                        bar_volume=(last.volume or 0.0),
                        today_cum=sum((c.volume or 0.0) for c in sess) + sum(v for _at, v in extra))


def rvol_runtime(cfg: RvolConfig, baseline: Optional[dict], *, slot: str,
                 bar_volume: float, today_cum: float) -> Optional[float]:
    """RVOL for the LIVE engine at one bar. Dispatch on the user's mode.

    slot       : the current bar's 'HH:MM'.
    bar_volume : the current bar's volume (used by per_bar).
    today_cum  : today's cumulative in-session volume up to AND INCLUDING this slot (used by
                 cumulative). The engine accumulates this from the session's completed bars.
    Returns None when the relevant baseline slot is missing/zero.
    """
    if not baseline:
        return None
    if cfg.mode == 'per_bar':
        # Tolerate a legacy flat {HH:MM: vol} baseline (no schema keys) as a per-bar table.
        bar = baseline.get('bar') if ('bar' in baseline or 'cum' in baseline) else baseline
        denom = (bar or {}).get(slot)
        return round(bar_volume / denom, 4) if denom and denom > 0 else None
    denom = baseline.get('cum', {}).get(slot)
    return round(today_cum / denom, 4) if denom and denom > 0 else None


def rvol_from_candles(cfg: RvolConfig, candles: list[Candle]) -> Optional[float]:
    """One-shot RVOL from a full multi-session candle buffer (Debug tab / confluence stack).

    Uses the LAST session in the buffer as 'today' and the preceding `length` sessions as the
    baseline, then evaluates the user's mode at today's latest in-session bar. Returns None when
    there are too few prior sessions or no in-session bars today.
    """
    if not candles:
        return None
    by_day = session_bars(candles)
    days = sorted(by_day)
    if len(days) < 2:
        return None
    today = days[-1]
    return rvol_today(cfg, build_baseline(candles, today, cfg.length), by_day[today])


# --- Compact per-session volumes -------------------------------------------------------------------
# An engine that keeps only a short candle buffer (SMC: 150 bars, about two sessions) cannot compute RVOL
# from that buffer: the baseline needs several COMPLETE prior sessions. These helpers keep just the
# volumes of each session ({date: (minute-of-day array, volume array)}, about 1 KB per 5-minute session)
# so the baseline survives the trim, and rebuild it with build_baseline itself - one formula, not two.

def absorb_sessions(store: dict, candles: list[Candle], keep: int,
                    open_minute: Optional[int] = None) -> bool:
    """Fold the in-session bars of `candles` (time-ordered) into `store`, one entry per session date.

    A session replaces the stored one for its date only when it has at least as many bars, so a later,
    shorter view of the same day (a trimmed buffer) never degrades it. The OLDEST date of a buffer may be
    cut off at the front by trimming; a session cut off at the front would understate every cumulative
    volume, so it is taken only when it starts no later than the session after it (or, for a one-day
    buffer, no later than the sessions already stored, else no later than `open_minute`, the market's
    opening minute-of-day, when given). The newest `keep` dates are kept. Returns True when the store
    changed."""
    by_day = session_bars(candles)
    if not by_day:
        return False
    days = sorted(by_day)
    first = {d: by_day[d][0].at.hour * 60 + by_day[d][0].at.minute for d in days}
    oldest = days[0]
    if len(days) > 1:
        ref = first[days[1]]
    else:
        others = [int(m[0]) for d, (m, _v) in store.items() if d != oldest and len(m)]
        ref = min(others) if others else open_minute
    changed = False
    for d in days:
        if d == oldest and ref is not None and first[d] > ref:
            continue                                   # front-truncated: not a whole session
        bars = by_day[d]
        have = store.get(d)
        if have is not None and len(have[0]) > len(bars):
            continue
        store[d] = (array('H', (c.at.hour * 60 + c.at.minute for c in bars)),
                    array('d', (float(c.volume or 0.0) for c in bars)))
        changed = True
    for d in sorted(store)[:-max(1, keep)]:
        del store[d]
        changed = True
    return changed


def sessions_open_minute(store: dict, cutoff: date) -> Optional[int]:
    """Earliest first-bar minute-of-day among the stored sessions before `cutoff` (None when none)."""
    mins = [int(m[0]) for d, (m, _v) in store.items() if d < cutoff and len(m)]
    return min(mins) if mins else None


def sessions_baseline(store: dict, cutoff: date, length: int = DEFAULT_LENGTH,
                      mode: Optional[str] = None) -> dict:
    """build_baseline() over the stored sessions before `cutoff` (same schema, same numbers as building
    it from the full candle history). With `mode`, only that mode's per-slot table is kept (the other is
    left empty) and slot keys are interned, so a cached baseline per symbol stays small."""
    history = []
    for d in sorted(d for d in store if d < cutoff)[-max(1, length):]:
        mins, vols = store[d]
        for m, v in zip(mins, vols):
            at = datetime(d.year, d.month, d.day, m // 60, m % 60)
            history.append(Candle(at=at, open=0.0, high=0.0, low=0.0, close=0.0, volume=v))
    base = build_baseline(history, cutoff, length)
    for key in ('bar', 'cum'):
        keep_it = mode is None or key == ('bar' if mode == 'per_bar' else 'cum')
        base[key] = {sys.intern(k): v for k, v in base[key].items()} if keep_it else {}
    return base


def rvol_from_sessions(cfg: RvolConfig, store: dict, cache: Optional[dict],
                       today_candles: list[Candle], buffer_starts_today: bool = False,
                       unbarred=None) -> Optional[float]:
    """RVOL at today's latest in-session bar from the stored prior sessions + today's bars.

    Equals rvol_from_candles() over the full multi-session history, without needing that history.
    `cache` (a dict the caller owns, e.g. on the symbol state) holds the built baseline; it is rebuilt
    when the session date, the lookback, the mode or the stored sessions change (the caller clears it
    after absorb_sessions). Cumulative mode returns None while today's bars are incomplete (they start
    after a normal open or have a hole: today_complete) - the figure would be understated. None too when
    fewer than the formula's minimum of prior sessions (2) are stored. `buffer_starts_today` is accepted
    for compatibility; completeness is now always checked."""
    by_day = session_bars(today_candles)
    if not by_day or not store:
        return None
    today = max(by_day)
    key = (today, cfg.length, cfg.mode)
    baseline = cache.get('baseline') if (cache is not None and cache.get('key') == key) else None
    if baseline is None:
        baseline = sessions_baseline(store, today, cfg.length, cfg.mode)
        if cache is not None:
            cache['key'], cache['baseline'] = key, baseline
    return rvol_today(cfg, baseline, by_day[today], unbarred=unbarred)


def rvol_thresholds(config: dict, mode: str) -> dict:
    """Per-mode ORB gate thresholds, so the gates stay calibrated to whichever metric is active.

    Reads `config['rvol_thresholds'][mode]`; falls back to flat legacy keys / safe defaults. Keys:
    watch (WATCH floor), ready (READY gate, was the hardcoded 1.25), confirm (breakout confirm).
    """
    table = (config.get('rvol_thresholds') or {})
    md = table.get(mode) or {}
    if mode == 'per_bar':
        return {
            'watch': float(md.get('watch', config.get('min_watch_rvol', 1.0))),
            'ready': float(md.get('ready', 1.25)),
            'confirm': float(md.get('confirm', config.get('min_confirm_rvol', 1.5))),
        }
    # cumulative — conservative principled defaults (PR-2 calibrates these empirically).
    return {
        'watch': float(md.get('watch', 1.0)),
        'ready': float(md.get('ready', 1.1)),
        'confirm': float(md.get('confirm', 1.2)),
    }
