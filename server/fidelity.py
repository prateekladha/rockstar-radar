"""Fidelity gate (Scanner Architecture v2 — P2 verification).

    python -m server.fidelity <YYYY-MM-DD> <user_id> [tickstore_dir]

Proves replay reproduces reality BEFORE we trust it as the boot path. For a completed session it:
  1. loads that day's captured ticks (P1 tick log),
  2. rebuilds a fresh engine for the captured symbols and restores the SAME RVOL baselines the live
     scanner used (`load_existing_baselines` reads the persisted baseline_<day>.json),
  3. replays the ticks through the authoritative ingest path (`replay_to_engine`),
  4. compares the best ORB state reached per symbol against that day's live SignalLog.

A clean diff (no mismatched / only-replay / only-live) means replay == the live run → safe to flip
`RADAR_REPLAY_RESTORE` on. A dirty diff names the exact symbol/field that diverged. Read-only, no FYERS.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

from radar.replay import STATE_PRIORITY, fidelity_diff, replay_stream

DEFAULT_ROOT = str(Path(__file__).resolve().parent.parent / 'data' / 'tickstore')
# Only these states are compared (what the live SignalLog records as actionable).
_TRACKED = set(STATE_PRIORITY)


def signal_log_best_states(rows) -> dict[str, str]:
    """{symbol -> best (highest-priority) state reached} from a day's SignalLog rows, for ORB only —
    the same notion replay tracks. Pure, so it's unit-tested without a DB."""
    best: dict[str, str] = {}
    for r in rows:
        if (getattr(r, 'strategy', None) or 'ORB') != 'ORB':
            continue
        st = r.state
        if st not in _TRACKED:
            continue
        if STATE_PRIORITY.get(st, 0) > STATE_PRIORITY.get(best.get(r.symbol, ''), 0):
            best[r.symbol] = st
    return best


def run(db, day: str, user_id: int, root: str = DEFAULT_ROOT, interval: int = 5) -> dict:
    """Replay the captured day and diff against the user's live SignalLog. Returns the fidelity report."""
    from radar.engine import RadarEngine
    from radar.models import Instrument
    from radar.service import load_existing_baselines
    from radar.utils import load_config
    from .models import SignalLog

    from radar.tickstore import symbols_for_day

    d = date.fromisoformat(day)
    symbols = symbols_for_day(root, day)   # one cheap streaming pass (no ticks held in RAM)
    if not symbols:
        return {'clean': False, 'error': f'no captured ticks for {day} under {root}'}

    config = load_config()
    try:     # the live scanner ran with the OWNER's RVOL lookback (radar.utils.load_config via RADAR_RVOL_LENGTH)
        from .models import User
        u = db.get(User, user_id)
        if u is not None and u.settings is not None and u.settings.rvol_length:
            config['rvol_length'] = int(u.settings.rvol_length)
    except Exception:
        pass
    engine = RadarEngine([Instrument(s) for s in symbols], config, d, mode='REPLAY')
    load_existing_baselines(engine, d)   # restore the SAME baselines the live run used (that lookback's file)
    # Memory-bounded streaming replay — the batch path OOMs the 1.5Gi scanner pod on a full session.
    result = replay_stream(engine, None, root, day, interval)

    rows = db.query(SignalLog).filter(SignalLog.user_id == user_id, SignalLog.day == day).all()
    live = signal_log_best_states(rows)
    report = fidelity_diff(result['best_state'], live)
    report['bars_replayed'] = result['bars']
    report['symbols'] = len(symbols)
    return report


if __name__ == '__main__':
    if len(sys.argv) < 3:
        print('usage: python -m server.fidelity <YYYY-MM-DD> <user_id> [tickstore_dir]')
        raise SystemExit(2)
    from .db import SessionLocal
    _root = sys.argv[3] if len(sys.argv) > 3 else DEFAULT_ROOT
    _db = SessionLocal()
    try:
        rep = run(_db, sys.argv[1], int(sys.argv[2]), _root)
    finally:
        _db.close()
    print(f"clean={rep.get('clean')}  match_ratio={rep.get('match_ratio')}  "
          f"matched={rep.get('matched')}  mismatched={len(rep.get('mismatched') or [])}  "
          f"only_replay={len(rep.get('only_replay') or [])}  only_live={len(rep.get('only_live') or [])}")
    for m in (rep.get('mismatched') or [])[:20]:
        print('  MISMATCH', m)
