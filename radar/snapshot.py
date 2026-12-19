"""Engine-state snapshot (Scanner Architecture v2 — P2 fidelity, exact-replay gate).

The SignalLog is a lossy journal (ACTIONABLE-only, sampled per scan cycle, drops transient + non-actionable
states), so it can't PROVE replay reconstructs the live engine's exact state. This module periodically dumps
each symbol's full DECISION state to the tickstore; the state-to-state gate then replays to a snapshot's
timestamp and diffs engine-state-against-snapshot, field by field — the direct exact-replay proof. The
snapshot doubles as a checkpoint a resume could restore from.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path


def _r(v, n: int = 2):
    try:
        return round(float(v), n)
    except (TypeError, ValueError):
        return None


def _iso(v):
    try:
        return v.isoformat() if v is not None else None
    except AttributeError:
        return None


def serialize_state(st) -> dict:
    """The fields that DEFINE the engine's decision for a symbol - what a faithful resume must land on.

    Read with getattr and defaults so a SymbolState that gains, renames or drops a field (the engine is
    changed by other work streams) can never make the snapshot writer raise - a raise here used to be
    swallowed by the tap and silently left the day with no snapshots. The DIFF_FIELDS below are the
    contract; everything else is context for the drill-down."""
    g = lambda name, default=None: getattr(st, name, default)
    op = g('opening')
    return {
        'state': g('state', ''),
        'side': g('side') or '',
        'confirmed_side': g('confirmed_side') or '',
        'entry': _r(g('entry')), 'stop': _r(g('stop')), 'target': _r(g('target')), 'net_rr': _r(g('net_rr')),
        'or_high': _r(getattr(op, 'high', None)) if op else None,
        'or_low': _r(getattr(op, 'low', None)) if op else None,
        'confirmed_at': _iso(g('confirmed_at')),
        'score': g('score'),
        # context only (not diffed): why the stock is where it is, and what the retest bookkeeping holds
        'reason': (g('reason') or '')[:240],
        'rvol': _r(g('rvol')),
        'provisional': bool(g('confirm_provisional') or g('retest_provisional')),
        'gap_bars': len(g('gap_ts') or ()),
        'held_bars': len(g('held_ts') or ()),
        'invalidation_bars': len(g('invalidation_ts') or ()),
    }


def snapshot_engine(engine, at: datetime) -> dict:
    """Full per-symbol decision state of a RadarEngine at `at` (serializable)."""
    with engine.lock:                      # a consistent picture: the feed thread mutates states meanwhile
        states = {sym: serialize_state(st) for sym, st in list(engine.states.items())}
    return {'at': at.isoformat(), 'session': str(getattr(engine, 'session', '')), 'states': states}


def snapshot_dir(root, day) -> Path:
    # `day` may be a date (the live tap passes journal.day) or an ISO string (the gate passes a CLI
    # arg). str() normalises both to 'YYYY-MM-DD' — without it, Path / date raised TypeError every
    # snapshot, silently (caught by the tap), so NO snapshot was ever written and the P2 gate had no data.
    return Path(root) / 'snapshots' / str(day)


def write_snapshot(root, day: str, at: datetime, snap: dict, scanner_id: str = '') -> Path:
    """Atomic write to <root>/snapshots/<day>/<HHMMSS>[_<scanner id>].json. The scanner id keeps each
    owner's snapshots apart: every scanner process shares this folder, and without it two of them wrote
    files a couple of seconds apart that could not be told from one another."""
    d = snapshot_dir(root, day)
    d.mkdir(parents=True, exist_ok=True)
    p = d / (at.strftime('%H%M%S') + (f'_{scanner_id}' if scanner_id else '') + '.json')
    tmp = p.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(snap))
    os.replace(tmp, p)
    return p


def list_snapshots(root, day: str, scanner_id: str | None = None) -> list:
    """The day's snapshots, oldest first. With `scanner_id`, only that scanner's (files written before ids
    were added carry none and are returned only when no id is asked for)."""
    d = snapshot_dir(root, day)
    files = sorted(d.glob('*.json')) if d.exists() else []
    if scanner_id is None:
        return files
    return [p for p in files if p.stem.endswith(f'_{scanner_id}')]


def read_snapshot(path) -> dict:
    return json.loads(Path(path).read_text())


# Fields that must match EXACTLY for a faithful resume (rvol/score are derived + float-noisy → excluded
# from the strict diff but kept in the snapshot for context).
DIFF_FIELDS = ('state', 'side', 'confirmed_side', 'entry', 'stop', 'target', 'or_high', 'or_low')


def diff_snapshot(replayed_states: dict, snap_states: dict) -> dict:
    """Per-symbol, per-field diff of a REPLAYED engine's state vs a live snapshot. Clean ⇒ exact replay."""
    syms = set(replayed_states) | set(snap_states)
    exact, diffs = 0, []
    for s in sorted(syms):
        r, l = replayed_states.get(s), snap_states.get(s)
        if r is None or l is None:
            diffs.append({'symbol': s, 'missing_in': 'replay' if r is None else 'snapshot'})
            continue
        fd = {f: [r.get(f), l.get(f)] for f in DIFF_FIELDS if r.get(f) != l.get(f)}
        if fd:
            diffs.append({'symbol': s, 'fields': fd, 'state': l.get('state')})   # state: the live one, for context
        else:
            exact += 1
    total = len(syms)
    return {'clean': not diffs, 'exact': exact, 'total': total,
            'match_ratio': (exact / total) if total else 1.0, 'diffs': diffs}


def state_trail(root, day, symbol: str, scanner_id: str | None = None, limit: int = 400) -> list:
    """One stock's decision state across the day's snapshots, collapsed to the moments it CHANGED (P3
    drill-down). Each item: {'at', 'state', 'side', 'entry', 'stop', 'target', 'reason', ...}. Unreadable
    snapshot files are skipped; snapshots taken outside the session (a scanner left up overnight) are
    ignored. Read-only; never raises on bad files."""
    out, last = [], None
    keys = ('state', 'side', 'confirmed_side', 'entry', 'stop', 'target', 'or_high', 'or_low', 'provisional')
    for p in list_snapshots(root, str(day), scanner_id):
        hhmmss = p.stem.split('_')[0]
        if not ('091500' <= hhmmss <= '160000'):
            continue
        try:
            snap = read_snapshot(p)
        except (OSError, ValueError):
            continue
        row = (snap.get('states') or {}).get(symbol)
        if row is None:
            continue
        key = tuple(row.get(k) for k in keys)
        if key != last:
            out.append({'at': snap.get('at'), **{k: row.get(k) for k in keys},
                        'reason': row.get('reason'), 'rvol': row.get('rvol'), 'score': row.get('score')})
            last = key
    return out[-limit:]
