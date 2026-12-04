"""State-to-state fidelity gate (Scanner Architecture v2 — P2, the EXACT-replay proof).

Unlike the SignalLog gate (server/fidelity.py), this diffs replay against a COMPLETE record of the live
engine's state: the periodic engine-state snapshots (radar/snapshot.py, written live when
RADAR_STATE_SNAPSHOT=1). For a snapshot taken at time T, we replay the day's ticks up to T and diff the
reconstructed engine state against the snapshot, field by field. Clean ⇒ replay reconstructs the EXACT
live state → the boot-cutover (resume from replay) is faithful.

    python -m server.fidelity_state <YYYY-MM-DD> [last|all|HHMMSS] [tickstore_dir]
"""
from __future__ import annotations

import sys
from datetime import date, datetime

DEFAULT_ROOT = '/app/data/tickstore'


def run_state(day: str, which: str = 'last', root: str = DEFAULT_ROOT, interval: int = 5) -> dict:
    """Replay to each selected snapshot's timestamp and diff engine-state vs the snapshot. `which`:
    'last' (default — the final snapshot, i.e. the fullest replay), 'all', or an 'HHMMSS' stem."""
    from radar.engine import RadarEngine
    from radar.models import Instrument
    from radar.replay import replay_stream
    from radar.service import load_existing_baselines
    from radar.snapshot import diff_snapshot, list_snapshots, read_snapshot, snapshot_engine
    from radar.tickstore import symbols_for_day
    from radar.utils import load_config

    snaps = list_snapshots(root, day)
    if not snaps:
        return {'error': f'no engine-state snapshots for {day} under {root} '
                          '(was RADAR_STATE_SNAPSHOT=1 that session?)'}
    if which == 'all':
        chosen = snaps
    elif which == 'last':
        chosen = snaps[-1:]
    else:
        chosen = [p for p in snaps if p.stem == which] or snaps[-1:]

    symbols = symbols_for_day(root, day)
    d = date.fromisoformat(day)
    cfg = load_config()
    results = []
    for p in chosen:
        snap = read_snapshot(p)
        T = datetime.fromisoformat(snap['at'])
        eng = RadarEngine([Instrument(s) for s in symbols], cfg, d, mode='REPLAY')
        load_existing_baselines(eng, d)
        replay_stream(eng, None, root, day, interval, until=T)
        replayed = snapshot_engine(eng, T)['states']
        rep = diff_snapshot(replayed, snap['states'])
        rep['at'] = snap['at']
        rep['file'] = p.name
        results.append(rep)
    return {'snapshots': results}


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('usage: python -m server.fidelity_state <YYYY-MM-DD> [last|all|HHMMSS] [tickstore_dir]')
        raise SystemExit(2)
    _day = sys.argv[1]
    _which = sys.argv[2] if len(sys.argv) > 2 else 'last'
    _root = sys.argv[3] if len(sys.argv) > 3 else DEFAULT_ROOT
    res = run_state(_day, _which, _root)
    if 'error' in res:
        print(res['error'])
        raise SystemExit(1)
    for r in res['snapshots']:
        print(f"snapshot {r['file']} ({r['at']}): clean={r['clean']} exact={r['exact']}/{r['total']} "
              f"match_ratio={r['match_ratio']:.3f} diffs={len(r['diffs'])}")
        for dd in r['diffs'][:15]:
            print('  DIFF', dd)
