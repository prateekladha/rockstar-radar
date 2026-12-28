"""What our own model has learned about each stock, on the Trades rows (owner 2026-12-22: show the learning on the stocks that
come for awaiting confirmation, open positions, working orders).

The model, its code and its data live outside this public repo. Its evening job writes ONE JSON document into the
`model_view` table (name 'latest'):

    {"as_of": "2026-12-22",                  # last finished day it learned from
     "since": "2026-11-26",                  # first day of the app's recorded signals
     "test": {"days": 1, "of": 60, "confident_days": 0, "avg": 0.0},   # the no-orders forward test so far
     "base": {"faded": 54, "rose": 51},      # all stocks, 5 years: per 100 (see below)
     "stocks": {"SBIN": {
         "orb": {"n": 4, "won": 1, "net": -1230},     # every ORB signal on it since `since`: what really happened,
         "smc": {"n": 9, "won": 4, "net": 310},       #   ₹2,000 risk each, after charges (same rules as the daily report)
         "gap_up": {"n": 212, "faded": 123},          # 5 years: days it opened >=1% up, and how many ended (3 pm) below the 9:20 price
         "gap_down": {"n": 190, "rose": 89},          # days it opened >=1% down, and how many ended above the 9:20 price
         "pick": {"day": "2026-12-22", "side": "SHORT", "net_pct": 0.3}}}}   # the model's latest pick of it, if any

Its morning job writes a second document (name 'today') at 9:20, the model's picks for the same day:

    {"day": "2026-12-23", "at": "09:20:05", "sure": false, "picks": [{"stock": "HAL", "side": "SHORT", "rank": 1}, ...]}

Both jobs run in the cluster (owner 2026-12-28: never on a laptop) and each leaves a status row, 'job_morning' / 'job_evening':

    {"job": "morning", "day": "2026-12-29", "ok": false, "error": "pull model-panel: ...", "started": "09:12", "ended": "09:13"}

so a missed or failed run shows on the Trades page instead of passing in silence.

Display only: nothing is allowed, refused or sized by it, and the page says the model is still under test."""
from __future__ import annotations

import json
import time

TTL = 60                      # seconds: the documents change twice a day (9:20 and the evening)
_cache = {'at': None, 'doc': None}


def _bare(symbol: str) -> str:
    s = str(symbol or '')
    s = s.split(':', 1)[1] if ':' in s else s
    return s[:-3] if s.endswith('-EQ') else s


def _read(db, name: str) -> dict:
    from .models import ModelView
    row = db.get(ModelView, name)
    try:
        d = json.loads(row.data) if row is not None and row.data else {}
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def _today_ist() -> str:
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime('%Y-%m-%d')


def _doc(db) -> dict:
    """The evening document, with 'today_picks' {stock: pick} from the morning one when it is for today."""
    now = time.monotonic()
    if _cache['at'] is not None and now - _cache['at'] < TTL:
        return _cache['doc']
    doc = _read(db, 'latest')
    if not isinstance(doc.get('stocks'), dict):
        doc = {}
    t = _read(db, 'today')
    if t.get('day') == _today_ist() and isinstance(t.get('picks'), list):
        doc = {**doc, 'today_picks': {str(p.get('stock')): {**p, 'sure': bool(t.get('sure')), 'at': t.get('at')}
                                      for p in t['picks'] if isinstance(p, dict) and p.get('stock')}}
    _cache.update(at=now, doc=doc)
    return doc


def card(db, symbol: str) -> dict | None:
    """The stock's card plus the facts every card needs (date, test so far, all-stock base), or None."""
    doc = _doc(db)
    sym = _bare(symbol)
    s = doc.get('stocks', {}).get(sym) if doc else None
    s = dict(s) if isinstance(s, dict) else {}
    today = (doc.get('today_picks') or {}).get(sym) if doc else None
    if today:
        s['today'] = today
    if not s:
        return None
    return {**s, 'as_of': doc.get('as_of'), 'since': doc.get('since'), 'test': doc.get('test'), 'base': doc.get('base')}


def attach(db, items: list) -> list:
    """Each row with `model` (its card) when the model has one. Never a reason for the page to fail."""
    out = []
    for i in items:
        try:
            c = card(db, i.get('symbol'))
            if c:
                i = {**i, 'model': c}
        except Exception as e:
            print(f'[model_view] card skipped: {type(e).__name__}')
            try:
                db.rollback()
            except Exception:
                pass
        out.append(i)
    return out


def clear_cache() -> None:
    _cache.update(at=None, doc=None)


def picks(db) -> dict:
    """The Trades page's own section (owner 2026-12-23: the morning picks shown on their own, not only on the rows):
    today's picks once the 9:20 run has written them, and how the model's latest finished day of picks went."""
    try:
        t = _read(db, 'today')
        doc = _read(db, 'latest')
    except Exception as e:
        print(f'[model_view] picks skipped: {type(e).__name__}')
        try:
            db.rollback()
        except Exception:
            pass
        return {}
    out = {}
    if t.get('day') == _today_ist() and isinstance(t.get('picks'), list):
        out['today'] = {'day': t['day'], 'at': t.get('at'), 'sure': bool(t.get('sure')),
                        'picks': [{'stock': str(p['stock']), 'side': p.get('side'), 'rank': p.get('rank'),
                                   'side_test': bool(p.get('side_test'))}
                                  for p in t['picks'] if isinstance(p, dict) and p.get('stock')]}
    stocks = doc.get('stocks') if isinstance(doc.get('stocks'), dict) else {}
    done = [(s, c['pick']) for s, c in stocks.items()
            if isinstance(c, dict) and isinstance(c.get('pick'), dict) and c['pick'].get('day')]
    if done:
        day = max(p['day'] for _, p in done)
        out['last'] = {'day': day, 'picks': [{'stock': s, 'side': p.get('side'), 'net_pct': p.get('net_pct'),
                                              'side_test': bool(p.get('side_test'))}
                                             for s, p in sorted(done) if p['day'] == day]}
    if doc.get('test'):
        out['test'] = doc['test']
    jobs = _jobs(db)
    if jobs:
        out['jobs'] = jobs
    return out


def _jobs(db) -> dict:
    """The two daily jobs' latest status rows: {'morning': {day, ok, error, ended}, 'evening': {...}}."""
    out = {}
    for job in ('morning', 'evening'):
        try:
            j = _read(db, f'job_{job}')
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            continue
        if j.get('day'):
            out[job] = {'day': str(j['day']), 'ok': bool(j.get('ok')), 'ended': j.get('ended'),
                        'error': str(j['error'])[:240] if j.get('error') else None}
    if out:                                       # the jobs are installed: a run that never wrote its row is shown too
        missed = _missed(out)
        if missed:
            out['missed'] = missed
    return out


def _now_ist():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def _missed(out: dict) -> list:
    """Jobs that should have finished by now on a market day but left no row for today (never started, or killed by memory
    or time limit before they could write one). Morning: done by 09:21, so checked from 09:30. Evening: starts 16:40,
    stopped by the cluster at 19:40 at the latest, so checked from 19:45."""
    try:
        from radar.utils import is_market_day
        now = _now_ist(); today, hm = now.strftime('%Y-%m-%d'), now.strftime('%H:%M')
        if not is_market_day(now.date()):
            return []
        return [job for job, at in (('morning', '09:30'), ('evening', '19:45'))
                if hm >= at and (out.get(job) or {}).get('day') != today]
    except Exception:
        return []
