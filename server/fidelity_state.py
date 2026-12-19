"""State-to-state fidelity gate (Scanner Architecture v2 - P2): does a RESUME land where live was?

While a session runs, the scanner saves the engine's full decision state every few minutes
(radar/snapshot.py, RADAR_STATE_SNAPSHOT=1). This tool re-runs that session the way a restart would -
radar/resume.py: the tick log plus the official candles from the session's candle journal - and, each time
the replay reaches a snapshot's moment, compares the rebuilt engine with what the live engine really held,
stock by stock and field by field.

It answers two questions at once:
  * is the resume faithful?  -> switch the boot cutover on (replayRestore.enabled) only when this is clean;
  * did live follow the rule? -> the replay is the engine fed in order, so a decision that differs is a
    place where the live path went its own way (this is how the 2026-12-11 late-candle bug shows up).

    python -m server.fidelity_state <YYYY-MM-DD> [last|all|HHMMSS] [scanner_id] [tickstore_dir]

Read-only, no broker calls. Run it after the close (it uses a full CPU for a few minutes).
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime

DEFAULT_ROOT = '/app/data/tickstore'

# States the tick path flips between from one tick to the next. A snapshot and a replay that stop a
# fraction of a second apart can legitimately disagree on these; the first live tick after a restart
# recomputes them. They are reported, but do not make the gate dirty.
# RECOVERING is the tick path's own "no completed candle in the last 10 minutes" hold after a restart.
TICK_STATES = frozenset({'NONE', 'NO_SETUP', 'WAIT_OR', 'WATCH', 'READY', 'BREAKOUT_PENDING', 'RECOVERING'})


def _decision_diff(diff: dict) -> bool:
    """True when a per-stock diff is more than the tick path's momentary state."""
    fields = diff.get('fields')
    if fields is None:
        return True
    # `side` is the tick path's too until a breakout confirms (after that it is `confirmed_side`), so a
    # difference in state and/or side alone is momentary when BOTH engines are in a tick-path state. The
    # diff only lists fields that differ, so the state itself has to be passed in when it is the same.
    rest = {k: v for k, v in fields.items() if k not in ('state', 'side')}
    if rest:
        return True
    a, b = fields.get('state') or (diff.get('state'), diff.get('state'))
    return not (a in TICK_STATES and b in TICK_STATES)


def owner_rvol_length(scanner_id: str):
    """The RVOL lookback the scanner `u<owner id>` ran with: its owner's setting (radar.utils.load_config gets it
    from RADAR_RVOL_LENGTH in the live scanner, which a replay process does not have). None when unknown."""
    import re
    m = re.fullmatch(r'u(\d+)', scanner_id or '')
    if not m:
        return None
    try:
        from server.db import SessionLocal
        from server.models import User
        with SessionLocal() as db:
            u = db.get(User, int(m.group(1)))
            return int(u.settings.rvol_length) if u is not None and u.settings is not None and u.settings.rvol_length else None
    except Exception:
        return None


def build_engines(day: str, scanner_id: str, root: str, config: dict):
    """The engines a scanner started with that morning: same instruments, baselines (the owner's RVOL lookback)
    and SMC history."""
    from radar.engine import RadarEngine
    from radar.models import Instrument
    from radar.selecting import read_selection
    from radar.service import load_existing_baselines, selection_archive_path, topup_smc_seed
    from radar.smc_engine import SMCEngine
    from radar.tickstore import symbols_for_day

    d = date.fromisoformat(day)
    sel = selection_archive_path(root, day, scanner_id)
    notes = []
    if sel.exists():
        _, info = read_selection(sel)
    else:
        info = [Instrument(s) for s in sorted(symbols_for_day(root, day))]
        notes.append('no archived selection for that day: instruments carry no prior-session levels, so '
                     'targets and reward-to-risk outcomes will not match live (states before a retest will)')
    length = owner_rvol_length(scanner_id)
    if length:
        config = dict(config, rvol_length=length)
    engine = RadarEngine(info, config, d)
    if load_existing_baselines(engine, d) == 0:
        notes.append('no RVOL baselines on disk for that day: no breakout can confirm in the replay')
    smc = SMCEngine(info, config)
    for symbol, base in engine.baselines.items():
        smc.set_rvol_baseline(symbol, base)          # SMC used the same baseline live (radar.service.start_live)

    def _levels(symbol):
        st = smc.states.get(symbol)
        return (list(st.order_blocks or []), list(st.fair_value_gaps or [])) if st else ([], [])
    engine.smc_provider = _levels
    try:
        topup_smc_seed(engine, smc, d, config)          # prior-session SMC history from the on-disk cache
    except Exception as e:
        notes.append(f'SMC history not loaded ({type(e).__name__}): order-block levels are missing')
    return engine, smc, notes


def run_state(day: str, which: str = 'last', scanner_id: str = '', root: str = DEFAULT_ROOT) -> dict:
    """Replay `day` once and diff against the chosen snapshots ('last', 'all' or an 'HHMMSS' stem)."""
    from radar.aggregator import LiveCandleBuilder
    from radar.resume import resume_session
    from radar.service import SessionJournal
    from radar.snapshot import diff_snapshot, list_snapshots, read_snapshot, snapshot_engine
    from radar.utils import load_config

    snaps = list_snapshots(root, day, scanner_id or None)
    if not snaps:
        return {'error': f'no engine-state snapshots for {day}'
                         + (f' scanner {scanner_id}' if scanner_id else '') + f' under {root}'}
    if which == 'all':
        chosen = snaps
    elif which == 'last':
        chosen = snaps[-1:]
    else:
        chosen = [p for p in snaps if p.stem.split('_')[0] == which] or snaps[-1:]

    config = load_config()
    engine, smc, notes = build_engines(day, scanner_id, root, config)
    journal = SessionJournal(date.fromisoformat(day))
    journal.suffix = scanner_id
    if not journal.candles_path.exists():
        notes.append(f'no candle journal {journal.candles_path.name}: no official candles, so no opening '
                     'range can be set in the replay')

    loaded = [(datetime.fromisoformat(s['at']), p, s) for p, s in ((p, read_snapshot(p)) for p in chosen)]
    loaded.sort(key=lambda x: x[0])
    results = []

    def compare(path, snap):
        def at(moment):
            rep = diff_snapshot(snapshot_engine(engine, moment)['states'], snap['states'])
            real = [x for x in rep['diffs'] if _decision_diff(x)]
            rep.update(at=snap['at'], file=path.name, decision_diffs=real,
                       decisions_clean=not real, tick_state_only=len(rep['diffs']) - len(real))
            results.append(rep)
        return at

    stats = resume_session(engine, smc, journal, root, loaded[-1][0], LiveCandleBuilder(engine.bar_minutes),
                           config, checkpoints=[(m, compare(p, s)) for m, p, s in loaded])
    return {'snapshots': results, 'notes': notes, 'stats': stats}


def summary(res: dict) -> dict:
    snaps = res['snapshots']
    return {'snapshots': len(snaps), 'clean': sum(1 for r in snaps if r['decisions_clean']),
            'worst_decision_diffs': max((len(r['decision_diffs']) for r in snaps), default=0),
            'all_clean': all(r['decisions_clean'] for r in snaps)}


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('usage: python -m server.fidelity_state <YYYY-MM-DD> [last|all|HHMMSS] [scanner_id] [tickstore_dir]')
        raise SystemExit(2)
    _day = sys.argv[1]
    _which = sys.argv[2] if len(sys.argv) > 2 else 'last'
    _sid = sys.argv[3] if len(sys.argv) > 3 else ''
    _root = sys.argv[4] if len(sys.argv) > 4 else DEFAULT_ROOT
    res = run_state(_day, _which, _sid, _root)
    if 'error' in res:
        print(res['error'])
        raise SystemExit(1)
    for n in res['notes']:
        print('NOTE:', n)
    print('replayed:', json.dumps(res['stats']))
    for r in res['snapshots']:
        print(f"snapshot {r['file']} ({r['at'][11:19]}): decisions {'CLEAN' if r['decisions_clean'] else 'DIFFER'} "
              f"- exact {r['exact']}/{r['total']}, decision differences {len(r['decision_diffs'])}, "
              f"momentary tick-state only {r['tick_state_only']}")
        for dd in r['decision_diffs'][:12]:
            print('  DIFF', dd)
    s = summary(res)
    print(f"RESULT: {s['clean']}/{s['snapshots']} snapshots clean; worst snapshot has "
          f"{s['worst_decision_diffs']} decision difference(s). "
          + ('GATE CLEAN.' if s['all_clean'] else 'GATE NOT CLEAN.'))
    raise SystemExit(0 if s['all_clean'] else 3)
