"""Restart rehearsal on a captured session (Scanner Architecture v2 - P2).

The fidelity gate (server/fidelity_state.py) proves the replay up to a moment. This proves the HANDOVER: it
kills an imaginary scanner at a chosen time of a real, recorded day, brings it back some minutes later
through the real boot path, lets the "live feed" carry on with the rest of that day's recorded ticks and
official candles, and compares the engine with what the uninterrupted live engine held at every later
snapshot.

    python -m server.resume_rehearsal <YYYY-MM-DD> <scanner_id> <HH:MM[:SS] crash> <gap minutes> [tickstore_dir]

What is real: `radar.service._resume_or_fall_back` (the function the scanner calls at boot, with its alive
stamp, journal cross-check and gap marking), the engine, the SMC engine, the candle builder, the day's
ticks, candles, baselines, selection and snapshots.
What is modelled: the clock (pinned to the restart moment), and the reconcile loop after the restart - an
official candle that had arrived while the scanner was "down" is delivered a few seconds after it is back,
oldest first, as the first fetch after a real restart would deliver it.

Read-only: nothing is written except a scratch marker in a temp folder. No broker calls. Safe to run in the
scanner pod after the close; it uses one CPU for a few minutes.
"""
from __future__ import annotations

import json
import os
import resource
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

DEFAULT_ROOT = '/app/data/tickstore'
REFETCH_DELAY = timedelta(seconds=5)       # how soon after the restart the first history fetch lands


def _signals_until(src: Path, moment: datetime, dest: Path) -> Path:
    """A copy of the signals journal holding only what had been DELIVERED by `moment`."""
    import csv
    with open(dest, 'w', newline='', encoding='utf-8') as out:
        try:
            with open(src, newline='', encoding='utf-8') as fh:
                reader = csv.DictReader(fh)
                writer = csv.DictWriter(out, fieldnames=reader.fieldnames or ['time_ist'])
                writer.writeheader()
                cut = moment.strftime('%Y-%m-%d %H:%M:%S')
                for row in reader:
                    if (row.get('delivered_time_ist') or row.get('time_ist') or '') <= cut:
                        writer.writerow({k: v for k, v in row.items() if k})
        except OSError:
            pass
    return dest


def _candles_until(src: Path, moment: datetime, dest: Path) -> Path:
    """A copy of the candle journal holding only the official candles that had ARRIVED by `moment`. Rows
    without an arrival time (journals from before 2026-12-14) are kept if their bar had closed by then."""
    import csv
    with open(dest, 'w', newline='', encoding='utf-8') as out:
        try:
            with open(src, newline='', encoding='utf-8') as fh:
                reader = csv.reader(fh)
                header = next(reader, None)
                if header:
                    w = csv.writer(out); w.writerow(header)
                    at_col = header.index('ingested_at_ist') if 'ingested_at_ist' in header else None
                    for row in reader:
                        stamp = row[at_col] if at_col is not None and len(row) > at_col else (row[7] if len(row) > 7 else '')
                        try:
                            when = datetime.fromisoformat(stamp) if stamp else datetime.fromisoformat(row[0]) + timedelta(minutes=6)
                        except ValueError:
                            continue
                        if when <= moment:
                            w.writerow(row)
        except OSError:
            pass
    return dest


def rehearse(day: str, scanner_id: str, crash_hhmm: str, gap_minutes: float, root: str = DEFAULT_ROOT) -> dict:
    from radar import service
    from radar.aggregator import LiveCandleBuilder
    from radar.resume import _mark_gap_for_reconcile, read_journal_candles, resume_session
    from radar.snapshot import diff_snapshot, list_snapshots, read_snapshot, snapshot_engine
    from radar.utils import IST, load_config, market_dt
    from server.fidelity_state import _decision_diff, build_engines

    d = date.fromisoformat(day)
    hh = (crash_hhmm + ':00')[:8]
    crash = datetime.fromisoformat(f'{day}T{hh}').replace(tzinfo=IST)
    restart = crash + timedelta(minutes=gap_minutes)
    config = load_config()
    engine, smc, notes = build_engines(day, scanner_id, root, config)
    real = service.SessionJournal(d)
    real.suffix = scanner_id
    scratch = tempfile.mkdtemp(prefix='resume-rehearsal-')
    # At a real restart the signals journal ends where the scanner stopped. This is a finished day, so
    # hand the boot path a copy cut off at the crash - otherwise it "remembers" the afternoon's signals.
    journal = SimpleNamespace(day=d, bar_ids=set(), anchor_ids=set(),
                              candles_path=_candles_until(real.candles_path, crash, Path(scratch) / 'candles.csv'),
                              events_path=_signals_until(real.events_path, crash, Path(scratch) / 'signals.csv'))
    snaps = [(datetime.fromisoformat(s['at']), p, s) for p, s in
             ((p, read_snapshot(p)) for p in list_snapshots(root, day, scanner_id or None))]
    after = [x for x in snaps if x[0] > restart]
    if not after:
        return {'error': f'no live snapshots after {restart.time()} to compare with'}

    # ---- the restart: the real boot function, on a pinned clock
    t0 = time.monotonic()
    with patch.dict(os.environ, {'RADAR_TICKSTORE_DIR': root}), \
         patch.object(service, 'now_ist', return_value=restart), \
         patch.object(service, '_last_alive', return_value=crash), \
         patch.object(service, '_resume_marker', return_value=Path(scratch) / 'marker.state'), \
         patch.object(service, 'write_health'), \
         patch.object(service, '_restore_tick_file_from_archive'):
        fell_back, crash_seen = service._resume_or_fall_back(engine, smc, journal, config, scanner_id)
    took = time.monotonic() - t0
    if fell_back or crash_seen is None:
        return {'error': 'the resume fell back to the old restore - see the [resume] lines above', 'notes': notes}
    _mark_gap_for_reconcile(engine, crash_seen, restart, include_open=True)      # as start_live does last

    waiting = sorted(s for s, st in engine.states.items() if st.state == 'CONFIRMED')
    ready = sorted(s for s, st in engine.states.items() if st.state == 'RETEST_READY')
    gap_marked = sum(len(st.gap_ts) for st in engine.states.values())

    # ---- the live feed takes over: the rest of the day, with a fresh candle builder
    end = max(m for m, _, _ in after)
    rows = read_journal_candles(real.candles_path, set(engine.states), d, engine.bar_minutes, end)
    officials = []
    for arrived, sym, candle in rows:
        if arrived <= crash:
            continue                                   # already in the replay
        if arrived <= restart:                         # fetched while "down": comes with the first fetch after
            arrived = restart + REFETCH_DELAY
        officials.append((arrived, sym, candle))
    results = []

    def compare(path, snap):
        def at(moment):
            rep = diff_snapshot(snapshot_engine(engine, moment)['states'], snap['states'])
            real = [x for x in rep['diffs'] if _decision_diff(x)]
            results.append({'file': path.name, 'at': snap['at'], 'exact': rep['exact'], 'total': rep['total'],
                            'decision_diffs': real})
        return at

    # the live service's first minute: nothing is evaluated for the bars of the gap until their candles land
    resume_session(engine, smc, journal, root, end, LiveCandleBuilder(bar_minutes=engine.bar_minutes), config,
                   start_after=restart, officials=officials,
                   checkpoints=[(m, compare(p, s)) for m, p, s in after])
    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024 if sys.platform == 'darwin' else 1024)
    differing = sorted({x['symbol'] for r in results for x in r['decision_diffs']})
    return {'day': day, 'crash': crash.isoformat(), 'restart': restart.isoformat(), 'resume_seconds': round(took, 1),
            'peak_memory_mb': round(peak_mb), 'waiting_for_retest_at_crash': waiting, 'retest_ready_at_crash': ready,
            'gap_bars_marked': gap_marked, 'after': results,
            'stocks_differing_after': differing, 'notes': notes,
            'snapshots_clean': sum(1 for r in results if not r['decision_diffs'])}


def main(argv: list) -> int:
    if len(argv) < 5:
        print('usage: python -m server.resume_rehearsal <YYYY-MM-DD> <scanner_id> <HH:MM crash> <gap minutes> '
              '[tickstore_dir]')
        return 2
    res = rehearse(argv[1], argv[2], argv[3], float(argv[4]), argv[5] if len(argv) > 5 else DEFAULT_ROOT)
    if 'error' in res:
        print('ERROR:', res['error'])
        return 1
    for n in res['notes']:
        print('NOTE:', n)
    b = lambda s: s.split(':')[1].rsplit('-', 1)[0]
    print(f"crash {res['crash'][11:19]} -> back {res['restart'][11:19]} | resumed in {res['resume_seconds']}s, "
          f"peak memory {res['peak_memory_mb']} MB")
    print(f"at the crash: waiting for a retest {[b(s) for s in res['waiting_for_retest_at_crash']]}, "
          f"retest-ready {[b(s) for s in res['retest_ready_at_crash']]}, gap bars marked {res['gap_bars_marked']}")
    n = len(res['after'])
    print(f"after the restart: {res['snapshots_clean']}/{n} later snapshots identical to the uninterrupted live "
          f"engine; stocks that ever differ: {[b(s) for s in res['stocks_differing_after']]}")
    shown = set()
    for r in res['after']:
        for x in r['decision_diffs']:
            if x['symbol'] not in shown:
                shown.add(x['symbol'])
                print(f"   first differs at {r['at'][11:19]}: {b(x['symbol'])} {json.dumps(x.get('fields'))[:200]}")
    last = res['after'][-1]
    print(f"at the end of the day ({last['at'][11:19]}): exact {last['exact']}/{last['total']}, "
          f"decision differences {len(last['decision_diffs'])}")
    for x in last['decision_diffs']:
        print(f"   {b(x['symbol'])}: resumed vs live {json.dumps(x.get('fields'))[:220]}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
