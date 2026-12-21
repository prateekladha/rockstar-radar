"""How often a target is really reached (owner 2026-12-21: "your R:R is not trustable" - and it was not: tickets promising
3 times the risk reached their target 5-12 times in 100). R:R only compares two distances; this says how often a stock
moves that far before the stop, by 15:00, from the time it is now.

`reach_table.json` was measured on a year of 5-minute prices (the 100 most traded stocks of each day, both directions,
~47,000 cases per time of day), with distances as a share of the stock's own average daily range. Display only: nothing
is allowed, refused or sized by it."""
from __future__ import annotations

import json
import time
from bisect import bisect_right
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _table() -> dict:
    d = json.loads((Path(__file__).with_name('reach_table.json')).read_text())
    d['by_time'] = [d['chance'][str(m)] for m in d['start_minute']]
    return d


def _between(axis: list, x: float):
    """(index, index, weight) of x on an axis; outside it: the nearest end."""
    if x <= axis[0]:
        return 0, 0, 0.0
    if x >= axis[-1]:
        return len(axis) - 1, len(axis) - 1, 0.0
    j = bisect_right(axis, x)
    return j - 1, j, (x - axis[j - 1]) / (axis[j] - axis[j - 1])


def chance(ref, stop, target, atr_pct, minute: int):
    """0..1, or None when it cannot be said (no level, no daily range, wrong side, too late in the day)."""
    try:
        ref, stop, target, atr = float(ref), float(stop), float(target), float(atr_pct) / 100 * float(ref)
    except (TypeError, ValueError):
        return None
    d = _table()
    if not (atr > 0 and ref > 0) or (target > ref) == (stop > ref) or stop == ref or target == ref \
            or minute > d['start_minute'][-1]:
        return None
    a = _between(d['start_minute'], minute)
    b = _between(d['target'], abs(target - ref) / atr)
    c = _between(d['stop'], abs(ref - stop) / atr)
    out = 0.0
    for i, wi in ((a[0], 1 - a[2]), (a[1], a[2])):
        for j, wj in ((b[0], 1 - b[2]), (b[1], b[2])):
            for k, wk in ((c[0], 1 - c[2]), (c[1], c[2])):
                out += wi * wj * wk * d['by_time'][i][j][k]
    return out


_ATR: dict = {}            # symbol -> (read at, daily range %)
_ATR_SECONDS = 1800


def _atr(db, sym: str):
    from .order_engine import _daily_atr_pct
    got = _ATR.get(sym)
    if got is None or time.monotonic() - got[0] > _ATR_SECONDS:
        got = _ATR[sym] = (time.monotonic(), _daily_atr_pct(db, sym))
    return got[1]


def for_ticket(db, item: dict, now=None, ref=None):
    """{'n': times in 100, 'what': 'target' | 'same'} for a ticket as the page shows it. A limit order is measured from
    its own price, a market one from the current price. Without a target (ORB): how often it gains as much as it risks.
    `ref`: measure from this price instead (an open position: the current one)."""
    try:
        from radar.utils import now_ist
        from .watchpins import bare
        now = now or now_ist()
        ref = ref or (item.get('entry') if item.get('order_type') == 'limit' else (item.get('ltp') or item.get('entry')))
        stop, target = item.get('stop'), item.get('target')
        minute = now.hour * 60 + now.minute
        if minute < 555 or not ref or not stop or (float(stop) >= float(ref) if item.get('side') == 'LONG' else float(stop) <= float(ref)):
            return None                                  # market not open yet, or already past the stop
        what = 'target'
        if target is None:
            target, what = 2 * float(ref) - float(stop), 'same'
        p = chance(ref, stop, target, _atr(db, bare(item['symbol'])), minute)
        return None if p is None else {'n': round(p * 100), 'what': what}
    except Exception as e:                               # a hint on the page: never a reason for the page to fail
        print(f'[reach] skipped: {type(e).__name__}')
        if db is not None:
            db.rollback()                                # a failed read leaves the session unusable until then
        return None
