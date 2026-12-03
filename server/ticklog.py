"""Tick-log completeness report (Scanner Architecture v2 — P1 gate).

    python -m server.ticklog <YYYY-MM-DD> [tickstore_dir]

Reads the captured tick log for an IST trading day and reports, per symbol: tick count, derived 5-minute
bars, and completeness vs the expected session grid (09:15–15:30). This is the signal that capture is
whole BEFORE we trust a replay built from it — the P2 fidelity gate runs only on a complete day.

Pure/offline: reads the append-only log (local PVC path or an object store), no engine, no FYERS.
"""
from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

from radar.tickstore import expected_bar_starts, read_ticks
from radar.utils import bar_start

DEFAULT_ROOT = str(Path(__file__).resolve().parent.parent / 'data' / 'tickstore')


def report(root: str, day: str, interval: int = 5, session_close: str = '15:30') -> dict:
    """Per-symbol capture report for `day`. Returns {total_ticks, symbols, rows:[(sym, ticks, bars,
    present, expected, missing)]}. `missing` is how many expected 5m bars have no data (gaps)."""
    # Stream once, aggregating per symbol only a tick COUNT and the SET of bar-starts that have data —
    # never the raw ticks (a full day is millions; accumulating them OOM-killed this report). Completeness
    # only needs which expected bar-starts are present, which the set gives directly.
    counts: dict[str, int] = defaultdict(int)
    seen: dict[str, set] = defaultdict(set)
    total = 0
    for t in read_ticks(root, day):
        total += 1
        counts[t.symbol] += 1
        seen[t.symbol].add(bar_start(t.time, interval))
    exp = expected_bar_starts(day, interval, session_close=session_close)
    exp_set = set(exp)
    rows = []
    for sym, n in counts.items():
        present = len(seen[sym] & exp_set)
        rows.append((sym, n, len(seen[sym]), present, len(exp), len(exp) - present))
    rows.sort(key=lambda r: (r[5], -r[1]))   # most-complete first; ties by more ticks
    return {'total_ticks': total, 'symbols': len(counts), 'rows': rows}


def _fmt(rep: dict) -> str:
    out = [f"ticks={rep['total_ticks']}  symbols={rep['symbols']}"]
    complete = sum(1 for r in rep['rows'] if r[5] == 0)
    out.append(f"complete symbols (no gaps): {complete}/{rep['symbols']}")
    out.append("  symbol               ticks  bars  present/expected  missing")
    for sym, nt, nb, pr, ex, ms in rep['rows'][-15:]:   # show the 15 worst (most gaps) last
        flag = '' if ms == 0 else '  <-- GAPS'
        out.append(f"  {sym:<20} {nt:>6} {nb:>5}   {pr:>3}/{ex:<3}         {ms:>4}{flag}")
    return '\n'.join(out)


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('usage: python -m server.ticklog <YYYY-MM-DD> [tickstore_dir]')
        raise SystemExit(2)
    _day = sys.argv[1]
    _root = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_ROOT
    print(_fmt(report(_root, _day)))
