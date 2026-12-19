"""Swing (multi-day) momentum: a monthly list of the strongest liquid stocks, and a PAPER model portfolio
that follows it so its results can be watched before any money is committed.

THE RULE (the same one tested in tools/backtest_swing.py over 2023-2026, where it returned about 18% a
year after costs with a 22% worst drawdown, against 9% for the Nifty 50 - and with a losing 2025):
  * universe     the 100 most heavily traded stocks as of today (20-day median traded value), taken from
                 the Nifty 500 list. Point-in-time on purpose: no stock is in the list because of what it
                 did afterwards;
  * filter       the stock is above its own 200-day average;
  * rank         by 6-month return, skipping the most recent week;
  * hold         the top 20, equal weight, rebalanced about once a month (every 21 trading days);
  * market gate  only while the Nifty 50 is above its 200-day average; otherwise the list is empty and the
                 portfolio moves to cash.
Decisions are made on a day's CLOSE and carried out at the NEXT day's open, with 0.25% charged per side.

This module only computes and records the MODEL portfolio; it places no orders itself. Each user's own swing
orders (paper or live, semi or auto) are prepared from the model's rebalance decisions by
server/swing_orders.py, which recompute() calls after stepping the model.
"""
from __future__ import annotations

import json
import statistics
import threading
from datetime import datetime

from sqlalchemy.orm import Session

from .models import SwingBars, SwingState

BENCH = 'NSE:NIFTY50-INDEX'
SLOTS = 20
TOP_LIQUID = 100
LOOKBACK, SKIP = 126, 5
TREND_MA = 200
REBALANCE_EVERY = 21          # trading days
COST_PER_SIDE = 0.0025
START_CAPITAL = 1000000.0      # ₹10 lakh (was ₹2 lakh: a ₹10,000 slot could not buy a stock above ~₹10,000)
MIN_BARS = TREND_MA + 5
HISTORY_DAYS = 360            # one FYERS request per symbol; about 245 trading days (the rule needs 205)
KEEP_ROWS = 300
FINAL_AFTER = '15:45'         # a day's bar is only trusted after this time (IST); before it, it is still forming
JOB_GAP_SECONDS = 3.0         # ~20 requests a minute, leaving room in the 30-a-minute data allowance for charts
MIN_COVERAGE = 0.8            # share of stocks that must have today's bar before a rebalance may be decided
MAX_PENDING_TRIES = 5         # trading days an unfilled order is carried before it is dropped
STALE_DAYS = 10               # a holding with no bar for this long (delisted/merged) is closed at its last price


# ---------------------------------------------------------------------------------------------------------
# Pure rule (unit-tested). `bars` maps symbol -> [[day, o, h, l, c, v], ...] oldest first.
# ---------------------------------------------------------------------------------------------------------
def _upto(rows: list, day: str) -> list:
    return [r for r in rows if r[0] <= day]


def market_ok(bench_rows: list, day: str) -> bool:
    rows = _upto(bench_rows, day)
    if len(rows) < TREND_MA:
        return False
    return rows[-1][4] > statistics.mean(r[4] for r in rows[-TREND_MA:])


def rank(bars: dict, day: str) -> list[dict]:
    """Every stock that passes the rule today, strongest first. Each: symbol, ret (6-month %), price,
    turnover_cr (20-day median traded value, crore), above_ma."""
    liquid = []
    for sym, rows in bars.items():
        if sym == BENCH:
            continue
        r = _upto(rows, day)
        if len(r) >= 20 and r[-1][0] == day:          # must have traded today
            liquid.append((statistics.median(x[4] * x[5] for x in r[-20:]), sym, r))
    liquid.sort(key=lambda t: -t[0])
    out = []
    for turn, sym, r in liquid[:TOP_LIQUID]:
        if len(r) < LOOKBACK + SKIP + 1 or len(r) < TREND_MA:
            continue
        close = r[-1][4]
        ma = statistics.mean(x[4] for x in r[-TREND_MA:])
        base = r[-1 - SKIP - LOOKBACK][4]
        if close <= ma or base <= 0:
            continue
        out.append({'symbol': sym, 'ret': round((r[-1 - SKIP][4] / base - 1) * 100, 1), 'price': close,
                    'turnover_cr': round(turn / 1e7, 1), 'above_ma': round((close / ma - 1) * 100, 1)})
    out.sort(key=lambda x: -x['ret'])
    for i, x in enumerate(out, 1):
        x['rank'] = i
    return out


def picks(bars: dict, day: str) -> tuple[bool, list[dict]]:
    """(market gate open?, the list to hold). The list is empty when the gate is closed."""
    ok = market_ok(bars.get(BENCH) or [], day)
    return ok, (rank(bars, day)[:SLOTS] if ok else [])


def _px(bars: dict, sym: str, day: str, idx: int):
    row = next((r for r in bars.get(sym) or [] if r[0] == day), None)
    return row[idx] if row else None


def restatement_ratio(old: list, new: list):
    """If FYERS has re-stated a stock's history for a split or bonus, return new/old price ratio; else None.

    A corporate action moves EVERY day before the ex-date by the same factor. A one-day correction (the
    exchange's official close replacing the last traded price) moves one day only. So compare the closes of
    the OLDEST ten days both versions share - they are before any recent ex-date however late FYERS restates,
    whereas recent stored days may already be in new terms - and call it a restatement only when at least
    five days agree with each other to within 1% and together differ from 1 by more than 2%."""
    old_by = {r[0]: r[4] for r in (old or [])}
    shared = [r[4] / old_by[r[0]] for r in (new or []) if (old_by.get(r[0]) or 0) > 0 and (r[4] or 0) > 0]
    ratios = sorted(shared[:-2][:10])
    if len(ratios) < 5:
        return None
    mid = ratios[len(ratios) // 2]
    if mid <= 0 or abs(mid - 1) <= 0.02 or any(abs(x / mid - 1) > 0.01 for x in ratios):
        return None
    return mid


def ex_date(old: list, new: list, ratio: float) -> str | None:
    """The first day already in NEW terms when FYERS re-stated a history by `ratio` (new/old): from that day on the
    stored (old) closes agree with the fresh ones; before it they differ by the ratio. When every shared day is
    restated (the store held nothing after the ex-date), the first fresh day after the last stored one. None if
    unclear."""
    old_by = {r[0]: r[4] for r in (old or []) if (r[4] or 0) > 0}
    shared = [(r[0], r[4] / old_by[r[0]]) for r in (new or []) if r[0] in old_by and (r[4] or 0) > 0]
    if not shared or not ratio:
        return None
    for i, (d, x) in enumerate(shared):
        if abs(x - 1) <= 0.01 and all(abs(y - 1) <= 0.01 for _, y in shared[i:]):
            return d if i > 0 and abs(shared[i - 1][1] / ratio - 1) <= 0.02 else None
    if all(abs(y / ratio - 1) <= 0.02 for _, y in shared[-3:]):
        last = max(old_by)
        return next((r[0] for r in (new or []) if r[0] > last), None)
    return None


def adjust_for_corporate_actions(pf: dict, ratios: dict, bars: dict | None = None) -> dict:
    """Restate holdings for the splits/bonuses in `ratios` ({symbol: new/old price ratio}). After a 1:1 bonus
    prices halve; a holding recorded before it still carries the old share count and entry, which would show
    as a -50% loss that never happened. Same money, in today's terms: more shares at a lower entry. This is
    a paper portfolio, so the share count may be fractional - whole-share rounding would itself create a
    gain or a loss on a small holding.

    `bars` (the re-stated history) guards one case: a holding bought AFTER the ex-date is already in new
    terms - its stored entry equals the re-stated open of its entry day - and must be left alone."""
    for h in (pf or {}).get('holdings', []):
        ratio = (ratios or {}).get(h['symbol'])
        if not ratio:
            continue
        o = _px(bars, h['symbol'], h['day'], 1) if bars else None
        if o and h.get('entry') and abs(h['entry'] / o - 1) <= 0.02:
            continue
        h['qty'] = round(h['qty'] / ratio, 4)
        h['entry'] = h['entry'] * ratio
        c = _px(bars, h['symbol'], h.get('last_day'), 4) if bars and h.get('last_day') else None
        if c:                                          # the re-stated close of the day it was last valued
            h['last'] = c
        elif h.get('last'):
            h['last'] = h['last'] * ratio
        h['adjusted'] = True
    return pf


def _coverage_ok(bars: dict, day: str) -> bool:
    """Enough of the universe has a bar for `day` to trust a ranking (a fetch that failed part-way must not
    make good holdings look like they dropped out of the list)."""
    known = [r for s_, r in bars.items() if s_ != BENCH and len(r) >= 20]
    if not known:
        return False
    def has(r):                                       # rows may run past `day` when history is being replayed
        for x in reversed(r):
            if x[0] == day:
                return True
            if x[0] < day:
                return False
        return False
    # only stocks that were trading around then count (a stock listed later is not "missing")
    live = [r for r in known if r[0][0] <= day]
    return bool(live) and sum(1 for r in live if has(r)) >= MIN_COVERAGE * len(live)


def step_portfolio(pf: dict, bars: dict, day: str) -> dict:
    """Advance the paper portfolio to `day` (idempotent: a day already recorded is left alone).
      1. orders decided earlier are filled at TODAY'S OPEN (sells first). An order whose stock has no bar
         today stays pending and is tried again on the following days;
      2. the portfolio is valued at today's close and added to the curve next to the Nifty;
      3. if a rebalance is due - and today's data is complete - today's list becomes the orders for the
         NEXT step."""
    pf = json.loads(json.dumps(pf)) if pf else {}
    pf.setdefault('cash', START_CAPITAL); pf.setdefault('start_capital', START_CAPITAL)
    pf.setdefault('holdings', []); pf.setdefault('pending', None); pf.setdefault('curve', [])
    pf.setdefault('trades', []); pf.setdefault('since_rebalance', REBALANCE_EVERY)
    if pf['curve'] and pf['curve'][-1][0] >= day:
        return pf
    bench = _px(bars, BENCH, day, 4)

    def sell(h, price):
        pf['cash'] += h['qty'] * price * (1 - COST_PER_SIDE)
        pf['trades'].append({'symbol': h['symbol'], 'in': h['day'], 'out': day, 'entry': h['entry'], 'exit': price,
                             'pct': round((price * (1 - COST_PER_SIDE) / (h['entry'] * (1 + COST_PER_SIDE)) - 1) * 100, 2)})
    # 1. fill what was decided earlier
    pend = pf.get('pending')
    if pend:
        keep, unsold = [], []
        for h in pf['holdings']:
            if h['symbol'] in pend['sell']:
                o = _px(bars, h['symbol'], day, 1)
                if o is None:                        # not trading today: stays held, the sell stays pending
                    keep.append(h); unsold.append(h['symbol']); continue
                sell(h, o)
            else:
                keep.append(h)
        pf['holdings'] = keep
        value = pf['cash'] + sum(h['qty'] * (_px(bars, h['symbol'], day, 1) or h.get('last', h['entry'])) for h in pf['holdings'])
        unbought = []
        for sym in pend['buy']:
            if any(h['symbol'] == sym for h in pf['holdings']):
                continue
            if len(pf['holdings']) >= SLOTS:
                if unsold:                           # its slot is still held by a sell that could not fill today
                    unbought.append(sym)
                continue
            o = _px(bars, sym, day, 1)
            if o is None:
                unbought.append(sym); continue
            qty = int(min(pf['cash'], value / SLOTS) / (o * (1 + COST_PER_SIDE)))
            if qty < 1:
                continue
            pf['cash'] -= qty * o * (1 + COST_PER_SIDE)
            pf['holdings'].append({'symbol': sym, 'qty': qty, 'entry': o, 'day': day})
        tries = pend.get('tries', 0) + 1
        if (unsold or unbought) and tries < MAX_PENDING_TRIES:
            pf['pending'] = {**pend, 'sell': unsold, 'buy': unbought, 'tries': tries}
        else:
            pf['pending'] = None
        if not pend.get('tries'):                    # the rebalance itself happened on the first fill day
            pf['since_rebalance'] = 0
            pf['last_rebalance'] = day
    # 2. value at the close; a holding that has stopped trading altogether is closed at its last price
    live = []
    for h in pf['holdings']:
        c = _px(bars, h['symbol'], day, 4)
        if c is not None:
            h['last'], h['last_day'], h['stale'] = c, day, 0
        else:
            h['stale'] = h.get('stale', 0) + 1
            if h['stale'] >= STALE_DAYS:
                sell(h, h.get('last', h['entry']))
                continue
        live.append(h)
    pf['holdings'] = live
    equity = pf['cash'] + sum(h['qty'] * h.get('last', h['entry']) for h in pf['holdings'])
    if not pf.get('start_day'):                      # kept for good, so "since" and the Nifty comparison never drift
        pf['start_day'], pf['start_bench'] = day, bench
    pf['curve'].append([day, round(equity, 2), bench])
    pf['since_rebalance'] += 1
    # 3. is a rebalance due? decide now, act at the next open - but only on complete data
    if pf['since_rebalance'] >= REBALANCE_EVERY and not pf.get('pending'):
        held = [h['symbol'] for h in pf['holdings']]
        complete = _coverage_ok(bars, day) and bench is not None and all(_px(bars, s_, day, 4) is not None for s_ in held)
        if complete:
            ok, lst = picks(bars, day)
            want = [x['symbol'] for x in lst]
            sell_, buy_ = [s_ for s_ in held if s_ not in want], [s_ for s_ in want if s_ not in held]
            if sell_ or buy_:
                pf['pending'] = {'decided': day, 'sell': sell_, 'buy': buy_, 'market_ok': ok}
            else:
                pf['since_rebalance'] = 0
                pf['last_rebalance'] = day
        # incomplete data: say nothing today and look again tomorrow
    pf['trades'] = pf['trades'][-200:]
    pf['curve'] = pf['curve'][-800:]
    return pf


# ---------------------------------------------------------------------------------------------------------
# Storage + the daily job
# ---------------------------------------------------------------------------------------------------------
def _get(db: Session, name: str):
    row = db.get(SwingState, name)
    try:
        return json.loads(row.data) if row and row.data else None
    except ValueError:
        return None


def _put(db: Session, name: str, data, commit: bool = True) -> None:
    row = db.get(SwingState, name) or SwingState(name=name)
    row.data, row.updated_at = json.dumps(data), datetime.utcnow()
    db.add(row)
    if commit:
        db.commit()


def load_bars(db: Session) -> dict:
    out = {}
    for row in db.query(SwingBars).all():
        try:
            out[row.symbol] = json.loads(row.bars or '[]')
        except ValueError:
            continue
    return out


UNIVERSE_MAX_AGE_DAYS = 30     # the index changes twice a year; a monthly re-download keeps the list current


def _read_list(path) -> list[str]:
    """Symbols from an NSE constituent CSV ("Company Name,Industry,Symbol,Series,ISIN Code"); [] if unusable."""
    import csv
    try:
        with open(path, encoding='utf-8-sig', newline='') as f:
            out = []
            for r in csv.DictReader(f):
                row = {k.strip().lower(): v.strip() for k, v in r.items() if isinstance(k, str) and isinstance(v, str)}
                if row.get('symbol') and row.get('series', 'EQ') == 'EQ':
                    out.append(f"NSE:{row['symbol']}-EQ")
    except (OSError, ValueError, csv.Error):
        return []
    out = list(dict.fromkeys(out))
    return out if len(out) >= 100 else []


def universe_symbols() -> list[str]:
    """The Nifty 500 list from disk. Two places, because the pods differ: the scanner pod's data volume holds
    the list the scanner downloads (universe_nifty500.csv) and hides the copy shipped in the image
    (nifty500.csv), which is what the web pod sees."""
    from radar.utils import ROOT
    for name in ('universe_nifty500.csv', 'nifty500.csv'):
        out = _read_list(ROOT / 'data' / name)
        if out:
            return out
    return []


def _download_universe() -> list[str]:
    """The current Nifty 500 list from the index provider (the scanner's own download helper); [] on failure."""
    import tempfile
    from pathlib import Path
    from radar import universe as U
    from radar.selecting import download_nifty_csv
    try:
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / 'nifty500.csv'
            download_nifty_csv(U.url_for('nifty500'), dest)
            out = _read_list(dest)
        return out if len(out) >= 480 else []      # the list is always close to 500; less means a bad download
    except Exception:
        return []


def _stored_universe(db: Session):
    doc = _get(db, 'universe')
    if isinstance(doc, list):                          # the first deployed shape
        doc = {'at': None, 'symbols': doc}
    return doc if isinstance(doc, dict) and doc.get('symbols') else None


def _universe(db: Session, renew: bool = False) -> list[str]:
    """The Nifty 500 list every pod agrees on: ONE copy, kept in the database. With `renew` (the refresh
    job), a copy that is missing or over a month old is replaced by a fresh download; if the download fails
    the stored copy stays, and with nothing stored the list on this pod's disk is used and stored."""
    doc = _stored_universe(db)
    age = None
    if doc and doc.get('at'):
        try:
            age = (datetime.utcnow() - datetime.fromisoformat(doc['at'])).days
        except ValueError:
            age = None
    if renew and (doc is None or age is None or age >= UNIVERSE_MAX_AGE_DAYS):
        fresh = _download_universe()
        if fresh:
            _put(db, 'universe', {'at': datetime.utcnow().isoformat(), 'symbols': fresh, 'source': 'download'})
            return fresh
    if doc:
        return list(doc['symbols'])
    disk = universe_symbols()
    if disk:                                           # no stamp: a later refresh still tries the download
        _put(db, 'universe', {'at': None, 'symbols': disk, 'source': 'disk'})
    return disk


_job_lock = threading.Lock()
_LEASE = 'swing-refresh'


def status(db: Session | None = None) -> dict:
    """Progress of the refresh job. Stored in the database so every pod reports the same thing."""
    st = (_get(db, 'status') if db is not None else None) or {}
    if st.get('running') and st.get('at'):
        try:                                        # a job that died without clearing its flag
            if (datetime.utcnow() - datetime.fromisoformat(st['at'])).total_seconds() > 600:
                st['running'] = False
        except ValueError:
            st['running'] = False
    return {'running': bool(st.get('running')), 'message': st.get('message', ''), 'at': st.get('at')}


def _set_status(db: Session, running: bool, message: str) -> None:
    _put(db, 'status', {'running': running, 'message': message, 'at': datetime.utcnow().isoformat()})


def _creds(db: Session):
    """Any FYERS login that is valid today (the bars are public market data)."""
    from . import scanners
    from .crypto import decrypt
    from .models import BrokerConnection
    for c in db.query(BrokerConnection).all():
        if (c.broker or 'fyers') == 'fyers' and c.app_id and c.token_enc and scanners._token_is_fresh_today(c):
            tok = decrypt(c.token_enc)
            if tok:
                return c.app_id, tok
    return None, None


def merge_rows(old: list, new: list) -> list:
    """Fresh rows replace stored ones day by day; stored days missing from the reply are KEPT (a short or
    empty reply must never wipe a good history). Trimmed to the most recent KEEP_ROWS."""
    by = {r[0]: r for r in (old or [])}
    by.update({r[0]: r for r in (new or [])})
    return [by[d] for d in sorted(by)][-KEEP_ROWS:]


def refresh(db: Session, strict: bool = False) -> dict:
    """Fetch the latest daily bars for the whole Nifty 500 list, recompute today's list and advance the paper
    portfolio. Safe to run again the same day. It is a slow, gentle job by design: one request per stock,
    about 20 a minute so open charts still get market data, roughly 25 minutes in all. Only one runs at a
    time across all pods.

    `strict` (the scheduled after-close run): today's bar must exist, otherwise nothing is fetched. A manual
    run works to the last COMPLETED session instead, so it can load data on a weekend or before the open."""
    import socket
    import time as _time
    from . import broker_orders
    from .models import EngineLease
    from .order_engine import _hold_lease
    holder = f'{socket.gethostname()}:{threading.get_ident()}'
    if not _job_lock.acquire(blocking=False):          # another thread of THIS process is running it
        return {'ok': False, 'busy': True, 'message': 'A refresh is already running.'}
    if not _hold_lease(db, holder, name=_LEASE, ttl=600):   # another pod is running it
        _job_lock.release()                            # ours to release: we acquired it just above
        return {'ok': False, 'busy': True, 'message': 'A refresh is already running.'}
    try:
        _set_status(db, True, 'starting')
        app_id, token = _creds(db)
        if not (app_id and token):
            _set_status(db, False, 'No broker login is valid today; the list was not refreshed.')
            return {'ok': False, 'message': 'No broker login is valid today; the list was not refreshed.'}
        cutoff = final_day_cutoff()                    # today's bar is not stored until it is final
        # Ask for the index alone first (one request). If it has no bar for the cutoff yet - a holiday the
        # calendar does not know, or FYERS publishing late - there is nothing new to compute, so stop here
        # instead of spending 500 requests to find that out.
        try:
            idx = [r for r in broker_orders.fetch_daily_bars(app_id, token, symbol=BENCH, days=10) if r[0] <= cutoff]
        except Exception as e:
            _set_status(db, False, f'The broker did not answer ({str(e)[:60]}); will retry.')
            return {'ok': False, 'message': 'The broker did not answer; will retry.'}
        if not idx or (strict and idx[-1][0] != cutoff):
            msg = f'No daily bar for {cutoff} yet (market holiday, or not published); nothing to refresh.'
            _set_status(db, False, msg)
            return {'ok': False, 'no_bar': True, 'message': msg}
        cutoff = idx[-1][0]                            # the last completed session (Friday, on a weekend)
        pf_now = _get(db, 'portfolio') or {}
        uni = _universe(db, renew=True)
        if not uni:                                    # never "succeed" with nothing to rank
            msg = 'The Nifty 500 list could not be found on this server; nothing was refreshed.'
            _set_status(db, False, msg)
            return {'ok': False, 'message': msg}
        # holdings and orders waiting to fill are fetched even if the stock has since left the index list
        extra = [h['symbol'] for h in pf_now.get('holdings', [])] + list((pf_now.get('pending') or {}).get('buy') or [])
        try:                                           # and whatever users still hold (a sell that did not fill...)
            from . import swing_orders
            extra += swing_orders.held_symbols(db)
        except Exception:
            db.rollback()
        todo = [BENCH] + uni + sorted(set(extra) - set(uni))
        restated = dict(_get(db, 'restated') or {})    # splits/bonuses seen but not yet applied to the portfolio
        have = {r.symbol: r for r in db.query(SwingBars).all()}
        failed = 0
        for n, sym in enumerate(todo, 1):
            if n % 20 == 1:
                _hold_lease(db, holder, name=_LEASE, ttl=600)          # still alive
                _set_status(db, True, f'fetching daily prices {n}/{len(todo)}')
            try:
                rows = broker_orders.fetch_daily_bars(app_id, token, symbol=sym, days=HISTORY_DAYS)
            except Exception:
                failed += 1
                if failed > 25 and failed > n / 2:        # the broker is not answering: stop, keep what we have
                    break
                rows = None
            rows = [r for r in (rows or []) if r[0] <= cutoff]
            if rows:
                row = have.get(sym) or SwingBars(symbol=sym)
                try:
                    old = json.loads(row.bars) if row.bars else []
                except ValueError:
                    old = []
                ratio = restatement_ratio(old, rows)
                if ratio:                              # history re-stated: the stored days are in old terms
                    ex = ex_date(old, rows, ratio)
                    if ex:                             # users' ledgers restate only shares bought before it
                        exd = dict(_get(db, 'restated_exdate') or {})
                        exd[sym] = ex
                        _put(db, 'restated_exdate', exd, commit=False)
                    old = [[r[0], r[1] * ratio, r[2] * ratio, r[3] * ratio, r[4] * ratio, r[5] / ratio] for r in old]
                    restated[sym] = restated.get(sym, 1.0) * ratio
                row.bars, row.updated_at = json.dumps(merge_rows(old, rows)), datetime.utcnow()
                db.add(row); have[sym] = row
                if ratio:
                    # ONE commit writes the re-stated rows and the ratio still owed to the portfolio: either
                    # both are saved or neither, so a crash can neither lose the adjustment nor double it.
                    _put(db, 'restated', restated, commit=True)
                elif n % 25 == 0:
                    db.commit()
            _time.sleep(JOB_GAP_SECONDS)
        db.commit()
        out = recompute(db, cutoff)
        msg = (f"done: list for {out.get('day')}, {len(out.get('picks') or [])} stocks"
               + (f'; {failed} symbols could not be fetched' if failed else ''))
        _set_status(db, False, msg)
        # A run only counts as done when it produced TODAY'S list from complete data. A broker outage (the
        # loop above gives up early) or a day FYERS has not published yet leaves it not-ok, so it is retried.
        done = out.get('day') == cutoff and bool(out.get('complete'))
        return {'ok': done, 'message': msg, **out}
    except Exception as e:
        db.rollback()
        _set_status(db, False, f'failed: {type(e).__name__}')
        raise
    finally:
        try:
            db.query(EngineLease).filter(EngineLease.name == _LEASE, EngineLease.holder == holder).delete(synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
        _job_lock.release()


def final_day_cutoff() -> str:
    """The latest day whose daily bar is complete: today once the market has closed, else yesterday."""
    from radar.utils import now_ist
    now = now_ist()
    if now.strftime('%H:%M') >= FINAL_AFTER:
        return now.date().isoformat()
    from datetime import timedelta
    return (now.date() - timedelta(days=1)).isoformat()


def recompute(db: Session, cutoff: str | None = None) -> dict:
    """Recompute the list and step the paper portfolio from the stored bars (no broker calls). Bars after
    `cutoff` are ignored: before the close, today's bar is still forming, and a list or a portfolio value
    built from an 11:00 price would be recorded as if it were the close."""
    cutoff = cutoff or final_day_cutoff()
    pf0 = _get(db, 'portfolio')
    # Only the current Nifty 500 list (plus what is held and the index) counts: a symbol that has left the
    # list keeps its stored rows but must neither be ranked nor be counted as "missing today".
    uni = set(_universe(db))
    keep = uni | {BENCH} | {h['symbol'] for h in (pf0 or {}).get('holdings', [])}
    bars = {s_: [r for r in rows if r[0] <= cutoff] for s_, rows in load_bars(db).items() if not uni or s_ in keep}
    bench = bars.get(BENCH) or []
    if len(bench) < MIN_BARS:
        return {'day': None, 'picks': [], 'message': 'Not enough history yet.'}
    day = bench[-1][0]
    ok, lst = picks(bars, day)
    ranked = rank(bars, day)
    latest = {'day': day, 'market_ok': ok, 'picks': lst, 'next': ranked[SLOTS:SLOTS + 10],
              'bench_close': bench[-1][4], 'complete': _coverage_ok(bars, day),
              'bench_ma': round(statistics.mean(r[4] for r in bench[-TREND_MA:]), 2)}
    _put(db, 'latest', latest)
    restated = _get(db, 'restated') or {}
    pf = adjust_for_corporate_actions(pf0, restated, bars)
    owed = dict(_get(db, 'restated_users') or {})     # a users' restatement that failed earlier: retried here
    for k, v in restated.items():
        owed[k] = owed[k] * v if k in owed else v
    if restated or owed:
        _users_restate(db, owed, bars, day)
    if restated:
        _put(db, 'portfolio', pf, commit=False)       # holdings restated and the debt cleared in ONE commit,
        _put(db, 'restated', {})                      # so it is applied exactly once
    # Walk the portfolio forward one trading day at a time so a missed day is still filled at ITS open.
    done = pf['curve'][-1][0] if pf and pf.get('curve') else None
    walk = [r[0] for r in bench if (done is None and r[0] == day) or (done is not None and r[0] > done)]
    decided_in_walk = None
    for d in walk:
        pf = step_portfolio(pf, bars, d)
        pend = pf.get('pending') or {}
        if pend.get('decided') == d and not pend.get('tries'):
            decided_in_walk = d
    if decided_in_walk and decided_in_walk != walk[-1]:
        # A late run (the decision day's own job never completed) decided AND filled a rebalance in one go: its fill
        # day's open has passed, so users' orders can no longer be prepared for it. Recorded for the Swing page.
        _put(db, 'missed', {'decided': decided_in_walk, 'at': datetime.utcnow().isoformat()}, commit=False)
    _put(db, 'portfolio', pf)
    try:                                              # users' own swing orders: never break the model's job
        from . import swing_orders
        swing_orders.after_model_update(db, pf)
    except Exception as e:
        db.rollback()
        print(f'[swing] user swing orders failed: {type(e).__name__}: {e}')
    return latest


def _users_restate(db: Session, ratios: dict, bars: dict, day: str) -> None:
    """Apply a split / bonus to users' own swing ledgers (swing_orders.apply_corporate_actions). It must never stop
    the model's daily job: on any failure the users' part is undone, the ratios are kept as owed
    ('restated_users', retried by the next run) and the failure is logged and shown on the Swing page - the model
    and every other user carry on."""
    from . import swing_orders
    try:
        with db.begin_nested():
            swing_orders.apply_corporate_actions(db, ratios, bars, day, _get(db, 'restated_exdate') or {})
        _put(db, 'restated_users', {}, commit=False)
    except Exception as e:
        print(f'[swing] split/bonus restatement of users\' holdings FAILED ({type(e).__name__}); kept as owed, retried '
              f'by the next run: {sorted(ratios)}')
        _put(db, 'restated_users', ratios, commit=False)


def reset_model_portfolio(db: Session) -> dict:
    """One-off: drop the stored model portfolio so the next recompute() starts a fresh one at START_CAPITAL.
    The old document is kept as 'portfolio_backup' (one copy, overwritten by the next reset). The ranked list,
    the daily bars and the universe are untouched, and so are users' own swing orders.

    The next recompute() (with no history) steps only the latest stored day: it values an empty portfolio,
    decides a rebalance on that close (since_rebalance starts at REBALANCE_EVERY) and fills it at the NEXT
    session's open, on the following day's run. Refused while a refresh is running."""
    if status(db).get('running'):
        return {'ok': False, 'message': 'A refresh is running; reset after it finishes.'}
    old = _get(db, 'portfolio')
    if old is not None:
        _put(db, 'portfolio_backup', {'at': datetime.utcnow().isoformat(), 'portfolio': old}, commit=False)
    for name in ('portfolio', 'restated'):           # a pending split adjustment belonged to the old holdings
        row = db.get(SwingState, name)
        if row is not None:
            db.delete(row)
    db.commit()
    return {'ok': True, 'start_capital': START_CAPITAL, 'backed_up': old is not None,
            'old_equity': ((old or {}).get('curve') or [[None, None]])[-1][1],
            'message': f'Model portfolio cleared; the next recompute starts at ₹{START_CAPITAL:,.0f}.'}


def view(db: Session) -> dict:
    latest = _get(db, 'latest') or {}
    pf = _get(db, 'portfolio') or {}
    curve = pf.get('curve') or []
    out = {'rule': {'slots': SLOTS, 'top_liquid': TOP_LIQUID, 'lookback_days': LOOKBACK, 'rebalance_days': REBALANCE_EVERY,
                    'cost_pct_per_side': COST_PER_SIDE * 100},
           'latest': latest, 'status': status(db)}
    if curve:
        start_cap = pf.get('start_capital') or curve[0][1]
        b0 = pf.get('start_bench') or curve[0][2]
        win = curve[-260:]
        we, wb = win[0][1], next((c[2] for c in win if c[2]), None)
        held = {h['symbol'] for h in pf.get('holdings', [])}
        for x in (latest.get('picks') or []):
            x['held'] = x['symbol'] in held
        out['portfolio'] = {
            'since': pf.get('start_day') or curve[0][0], 'asof': curve[-1][0], 'start_capital': start_cap,
            'equity': curve[-1][1], 'cash': round(pf.get('cash', 0), 2),
            'return_pct': round((curve[-1][1] / start_cap - 1) * 100, 2),
            'bench_return_pct': round((curve[-1][2] / b0 - 1) * 100, 2) if b0 and curve[-1][2] else None,
            'holdings': [{**h, 'pct': round((h.get('last', h['entry']) / h['entry'] - 1) * 100, 2)} for h in pf.get('holdings', [])],
            'pending': pf.get('pending'), 'last_rebalance': pf.get('last_rebalance'),
            'next_rebalance_in': max(0, REBALANCE_EVERY - pf.get('since_rebalance', 0)),
            'trades': (pf.get('trades') or [])[-30:][::-1],
            # both lines start at 100 on the first day SHOWN (the last ~12 months)
            'curve_from': win[0][0],
            'curve': [[c[0], round(c[1] / we * 100, 2), round(c[2] / wb * 100, 2) if wb and c[2] else None] for c in win]}
    return out
