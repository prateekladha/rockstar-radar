"""Late-start rehearsal on a captured session: the scanner's FIRST start of the day happens at a chosen time
after the opening range (a late broker login), nothing before it was watched, and the official candles of
the missed bars are caught up (RadarEngine.enable_late_start). It then carries on with the rest of the day's
recorded ticks and official candles, and is compared with what the scanner that ran all day held at every
later snapshot.

    python -m server.late_start_rehearsal <YYYY-MM-DD> <scanner_id> <HH:MM[:SS] start> [tickstore_dir]

What is real: the engine (with its late-start marking), the reconcile loop's per-candle rule (take_official
in radar/resume.py), the day's ticks after the start, baselines, selection, SMC history and snapshots.
What is modelled:
  * the first REST fetch of each stock after the start: one per stock, `FETCH_GAP` seconds apart in the
    loop's order (opening ranges first), returning every bar completed by then. The live scanner of that day
    only fetched stocks it had a reason to, so its journal lacks many of those bars: a missing one is built
    from the day's ticks (official copies can differ a little - a known source of small differences);
  * after that, official candles arrive when they did that day (the journal's arrival times).
The SMC engine gets today's official bars from before the start as the live service gives them on a late
start (merge_bars_into_smc, at each stock's fetch); `feed_smc=False` shows the difference without it.

Read-only: no broker calls, nothing written. Uses one CPU for a few minutes.
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

DEFAULT_ROOT = '/app/data/tickstore'
FIRST_FETCH_AFTER = 5.0     # seconds from the start to the first history request
FETCH_GAP = 2.5             # the limiter's spacing between requests


def rehearse(day: str, scanner_id: str, start_hhmm: str, root: str = DEFAULT_ROOT, feed_smc: bool = True) -> dict:
    from radar.aggregator import LiveCandleBuilder
    from radar.resume import read_journal_candles, resume_session
    from radar.service import SessionJournal
    from radar.snapshot import diff_snapshot, list_snapshots, read_snapshot, snapshot_engine
    from radar.tickstore import derive_bars, read_ticks
    from radar.utils import IST, load_config, market_dt
    from server.fidelity_state import _decision_diff, build_engines

    d = date.fromisoformat(day)
    start = datetime.fromisoformat(f'{day}T{(start_hhmm + ":00")[:8]}').replace(tzinfo=IST)
    config = load_config()
    engine, smc, notes = build_engines(day, scanner_id, root, config)
    syms = sorted(engine.states)
    real = SessionJournal(d)
    real.suffix = scanner_id
    snaps = [(datetime.fromisoformat(s['at']), p, s) for p, s in
             ((p, read_snapshot(p)) for p in list_snapshots(root, day, scanner_id or None))]
    after = [x for x in snaps if x[0] > start]
    if not after:
        return {'error': f'no live snapshots after {start.time()} to compare with'}
    end = max(m for m, _, _ in after)
    bar = timedelta(minutes=engine.bar_minutes)
    grace = timedelta(seconds=float(config.get('history_confirmation_grace_seconds', 12)))

    # official candles of the day (the journal), and tick-built stand-ins for bars it does not have
    journal = read_journal_candles(real.candles_path, set(syms), d, engine.bar_minutes, end)
    official = {(s, c.at): (arr, c) for arr, s, c in journal}
    ticks: dict = {s: [] for s in syms}
    for t in read_ticks(root, day):
        if t.symbol in ticks and t.time < start + timedelta(minutes=2):
            ticks[t.symbol].append(t)
    first_fetch = {s: start + timedelta(seconds=FIRST_FETCH_AFTER + FETCH_GAP * i) for i, s in enumerate(syms)}
    officials, stand_ins = [], 0
    for s in syms:
        fetch = first_fetch[s]
        seen = set()
        for c in derive_bars(ticks[s], engine.bar_minutes):            # every bar completed by the first fetch
            if c.at + bar + grace > fetch:
                continue
            arr_c = official.get((s, c.at))
            if arr_c is None:
                stand_ins += 1
            officials.append((fetch, s, arr_c[1] if arr_c else c))
            seen.add(c.at)
        for (sym, at), (arr, c) in official.items():                   # journal bars not covered above
            if sym != s or at in seen:
                continue
            officials.append((fetch if at + bar + grace <= fetch else max(arr, fetch), s, c))

    # the scanner starts: nothing watched before `start`; the late-start catch-up is on
    engine.enable_late_start(start)
    results = []

    # what the reconcile loop hands SMC on a late start (radar/service.merge_bars_into_smc): each stock's
    # official bars up to the bar in progress at the start, once each, when they arrive
    from radar.service import merge_bars_into_smc
    from radar.utils import bar_start as _bs
    last_slot = _bs(start, engine.bar_minutes)
    smc_feeds = []
    if feed_smc:
        by_arrival: dict = {}
        for arr, s_, c in officials:
            if c.at <= last_slot:
                by_arrival.setdefault((arr, s_), []).append(c)
        for (arr, s_), bars in sorted(by_arrival.items()):
            smc_feeds.append((arr + timedelta(milliseconds=100),
                              (lambda sym, bs: (lambda m: merge_bars_into_smc(smc, sym, bs)))(s_, bars)))

    def compare(path, snap):
        def at(moment):
            rep = diff_snapshot(snapshot_engine(engine, moment)['states'], snap['states'])
            results.append({'file': path.name, 'at': snap['at'], 'exact': rep['exact'], 'total': rep['total'],
                            'decision_diffs': [x for x in rep['diffs'] if _decision_diff(x)]})
        return at

    stub = type('J', (), {'day': d, 'bar_ids': set(), 'anchor_ids': set(),
                          'candles_path': Path('/nonexistent'), 'events_path': Path('/nonexistent')})()
    resume_session(engine, smc, stub, root, end, LiveCandleBuilder(bar_minutes=engine.bar_minutes), config,
                   start_after=start, officials=officials,
                   checkpoints=sorted(smc_feeds + [(m, compare(p, s)) for m, p, s in after], key=lambda x: x[0]))
    differing = sorted({x['symbol'] for r in results for x in r['decision_diffs']})
    return {'day': day, 'start': start.isoformat(), 'after': results, 'stocks_differing_after': differing,
            'stand_ins': stand_ins, 'notes': notes,
            'confirmed_from_catch_up': sorted(s for s, st in engine.states.items()
                                              if st.confirmed_at is not None and st.confirmed_at <= start),
            'snapshots_clean': sum(1 for r in results if not r['decision_diffs'])}


def main(argv: list) -> int:
    if len(argv) < 4:
        print('usage: python -m server.late_start_rehearsal <YYYY-MM-DD> <scanner_id> <HH:MM start> [tickstore_dir]')
        return 2
    res = rehearse(argv[1], argv[2], argv[3], argv[4] if len(argv) > 4 else DEFAULT_ROOT)
    if 'error' in res:
        print('ERROR:', res['error'])
        return 1
    for n in res['notes']:
        print('NOTE:', n)
    b = lambda s: s.split(':')[1].rsplit('-', 1)[0]
    n = len(res['after'])
    print(f"late first start at {res['start'][11:19]}: breakouts before it caught up "
          f"{[b(s) for s in res['confirmed_from_catch_up']]} ({res['stand_ins']} pre-start bars built from ticks)")
    print(f"after the start: {res['snapshots_clean']}/{n} later snapshots decision-identical to the all-day scanner; "
          f"stocks that ever differ: {[b(s) for s in res['stocks_differing_after']]}")
    shown = set()
    for r in res['after']:
        for x in r['decision_diffs']:
            if x['symbol'] not in shown:
                shown.add(x['symbol'])
                print(f"   first differs at {r['at'][11:19]}: {b(x['symbol'])} {json.dumps(x.get('fields'))[:220]}")
    last = res['after'][-1]
    print(f"at the end ({last['at'][11:19]}): exact {last['exact']}/{last['total']}, "
          f"decision differences {len(last['decision_diffs'])}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
