"""FYERS's own day figures for LIVE accounts (owner's rule 2026-12-17: every live P&L the app shows matches FYERS).

Per user and trading day: gross realised P&L (FYERS's realised P&L report), the ACTUAL charges (FYERS's charges
report) and net, kept in `fyers_day_pnl`. Read-only against FYERS.

  * A past day is immutable once `final` (see `refresh` for when that is): fetched once and never again.
  * Today is provisional: the Insights page shows the engine's positions snapshot; FYERS's reports do not list
    today during the session (verified 2026-12-17) and are asked for only after the close, never as final.
  * Never called from the engine. A web request only STARTS a background refresh, at most one per user every
    REFRESH_SECONDS (across pods when Valkey is there), bounded to MAX_DAYS back and MAX_REPORT_DAYS_PER_RUN report
    days a run, with a pause between calls; during market hours only today and the previous day are read. The calls
    queue on the separate data allowance (broker_orders._report), so they can never delay or pause order placement.
"""
from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import FyersDayPnl, Order, SwingOrder, User

MAX_DAYS = 90                    # how far back the Insights page may ask
REFRESH_SECONDS = 300            # at most one refresh run per user and slot in this time
REREAD_SECONDS = 60              # ... and one user-requested re-read of a day
MAX_REPORT_DAYS_PER_RUN = 12     # traded days read from the reports in one run (2-3 calls each)
CALL_GAP_SECONDS = 4.5           # pause between report calls: leaves the data allowance to the charts
RECHECK_SECONDS = 1800           # a provisional row is not asked for again sooner than this
ZERO_CONFIRMATIONS = 2           # DIFFERENT days on which a day must be found empty in both reports to be final as 0
ZERO_FINAL_AFTER_DAYS = 2        # ... and the confirming run is on day d+2 or later
REVERIFY_AFTER_DAYS = 7          # a final day is read ONE more time this many days later and compared
TODAY_REPORT_FROM = '15:45'      # today's reports are asked for only after the close (provisional, never final)
BULK_UNTIL, BULK_FROM = '09:15', '15:45'   # on a market day older days are read only before / after these times
FINAL_FROM_NEXT_DAY = '08:00'    # a day can be final only when fetched after this time on a later day
TOLERANCE = 0.05                 # rupees: charges in the two reports, and rows vs the summary's gross
LOCK_SECONDS = 900               # the cross-pod run lock outlives the longest run (released when the run ends)
INTRADAY_PRODUCTS = ('intraday', 'co', 'bo')
DELIVERY_PRODUCTS = ('cnc', 'delivery', 'mtf')

_LOCK = threading.Lock()
_LAST_RUN: dict = {}             # (user id, slot) -> monotonic time of the last run started
_RUNNING: set = set()


def stored(db: Session, user: User, frm: date, to: date) -> dict:
    """{'YYYY-MM-DD': FyersDayPnl} already kept for the user in the range."""
    rows = db.query(FyersDayPnl).filter(FyersDayPnl.user_id == user.id, FyersDayPnl.day >= frm.isoformat(),
                                        FyersDayPnl.day <= to.isoformat()).all()
    return {r.day: r for r in rows}


def _bulk_window(now) -> bool:
    """Older days are read strictly outside the session: any time on a non-market day, else before 09:15 or from
    15:45."""
    from radar.utils import is_market_day
    hm = now.strftime('%H:%M')
    return (not is_market_day(now.date())) or hm < BULK_UNTIL or hm >= BULK_FROM


def wanted(db: Session, user: User, frm: date, to: date, now=None, slot: str = 'all', only=None) -> list:
    """Trading days in the range that still need FYERS's figures, newest first. A day is wanted when it has no row,
    or a row that is not final and was last read more than RECHECK_SECONDS ago, or a final row due its one
    re-verification a week later. Nothing older than MAX_DAYS.
      RECENT days - today (only after the close) and the previous trading day - may be read at any time.
      Older days (the BULK backfill, re-verification included) only outside the session.
    slot='recent' / 'bulk' returns only that part. `only` (a set of days the user asked to re-read) are returned
    whatever the time of day, final or not (a final day's figures change only if the new read is final quality)."""
    from radar.utils import is_market_day, now_ist
    now = now or now_ist()
    today = now.date()
    frm = max(frm, today - timedelta(days=MAX_DAYS))
    to = min(to, today if now.strftime('%H:%M') >= TODAY_REPORT_FROM else today - timedelta(days=1))
    have = stored(db, user, frm, to) if frm <= to else {}
    recent_cut = datetime.utcnow() - timedelta(seconds=RECHECK_SECONDS)
    bulk_ok = _bulk_window(now)
    prev = today - timedelta(days=1)                  # the previous trading day (whatever the range asked for)
    while not is_market_day(prev) and (today - prev).days < 15:
        prev -= timedelta(days=1)
    out, d = [], to
    while d >= frm:
        if is_market_day(d):
            is_recent = d >= prev
            r = have.get(d.isoformat())
            if only is not None:
                ok = d in only
            else:
                ok = (slot in ('all', 'recent')) if is_recent else (slot in ('all', 'bulk') and bulk_ok)
                if ok and r is not None:
                    if r.final:
                        ok = (not is_recent) and not r.reverified and (today - d).days >= REVERIFY_AFTER_DAYS
                    else:
                        ok = not (r.fetched_at and r.fetched_at > recent_cut)
            if ok:
                out.append(d)
        d -= timedelta(days=1)
    return out


def _app_order_ids(db: Session, user: User) -> set:
    """Every broker order id the app ever attached to one of the user's live rows (intraday legs incl. replaced
    ones, adopted FYERS-placed rows, and swing delivery orders)."""
    ids = set()
    for o in db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live').all():
        for v in (o.broker_order_id, o.stop_order_id, o.target_order_id, o.exit_order_id,
                  *str(o.past_order_ids or '').split(',')):
            if v and len(str(v)) > 1:
                ids.add(str(v))
    for o in db.query(SwingOrder).filter(SwingOrder.user_id == user.id, SwingOrder.mode == 'live').all():
        if o.broker_order_id:
            ids.add(str(o.broker_order_id))
    return ids


def _app_days(db: Session, user: User, frm: date, to: date, intraday_only: bool = False) -> set:
    """IST days in the range on which a live app order filled or closed, or a live swing order filled.
    intraday_only=True leaves the swing (delivery) orders out: a day with only an app delivery BUY has charges but no
    realised P&L, exactly like a hand delivery buy."""
    from datetime import timezone
    from radar.utils import IST
    out = set()

    def ist_day(t):
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(IST).date()
    for o in db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.sim == 0).all():
        for t in (o.filled_at, o.closed_at if o.status == 'closed' else None):
            if t is not None and frm <= ist_day(t) <= to:
                out.add(ist_day(t))
    if intraday_only:
        return out
    for o in db.query(SwingOrder).filter(SwingOrder.user_id == user.id, SwingOrder.mode == 'live',
                                         ~SwingOrder.side.like('ADJ%')).all():   # a split/bonus row is no trade
        if o.filled_at is not None and frm <= ist_day(o.filled_at) <= to:
            out.add(ist_day(o.filled_at))
    return out


def _bare(sym: str) -> str:
    return str(sym or '').split(':')[-1].replace('-EQ', '')


def _is_cash(segment: str) -> bool:
    """Equity cash segment ('NSE_CASH', 'BSE_CASH'; a row with no segment is taken as cash)."""
    seg = str(segment or '').upper()
    return not seg or 'CASH' in seg or seg in ('CM', 'EQ', 'EQUITY')


def _fy_segments(frm: date, to: date) -> list:
    """[(from, to)] split at 1 April: FYERS's reports are per financial year."""
    out, a = [], frm
    while a <= to:
        fy_end = date(a.year if a.month < 4 else a.year + 1, 3, 31)
        b = min(to, fy_end)
        out.append((a, b))
        a = b + timedelta(days=1)
    return out


def _save(db: Session, user: User, key: str, vals: dict, *, force: bool = False, touch: bool = True) -> bool:
    """Insert or update the user's row for the day. Another pod may insert the same day at the same moment: the
    unique key then refuses ours, and the row that exists is updated instead. A final row is left alone unless
    `force` (the one re-verification)."""
    for attempt in (0, 1):
        row = db.query(FyersDayPnl).filter(FyersDayPnl.user_id == user.id, FyersDayPnl.day == key).first()
        if row is None:
            row = FyersDayPnl(user_id=user.id, day=key)
            db.add(row)
        elif row.final and not force:
            db.rollback()
            return False                              # a final day is immutable
        for k, v in vals.items():
            setattr(row, k, v)
        if touch or row.fetched_at is None:
            row.fetched_at = datetime.utcnow() if touch else datetime.utcnow() - timedelta(seconds=RECHECK_SECONDS + 1)
        try:
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            if attempt:
                raise
    return False


_STATUS: dict = {}               # user id -> {'at': iso time, 'unread': n days, 'why': text}: the last run's outcome


STATUS_SECONDS = 6 * 3600        # how long a "could not read" status is kept


def run_status(user: User) -> dict:
    """What the last refresh run could NOT read for the user ({} when it read everything it tried): {'at', 'unread',
    'why'}. Shared across pods through Valkey (with a TTL) when there is one, else this pod's memory."""
    import json
    try:
        from .broker_orders import _valkey_client
        c = _valkey_client()
        if c is not None:
            v = c.get(f'fyers-pnl-status:{user.id}')
            if v:
                return dict(json.loads(v.decode() if isinstance(v, bytes) else v))
            return {}
    except Exception:
        pass
    with _LOCK:
        return dict(_STATUS.get(user.id) or {})


def _set_status(user: User, unread: int, why: str = '') -> None:
    import json
    val = {'at': datetime.utcnow().isoformat(), 'unread': int(unread), 'why': why} if unread else None
    with _LOCK:
        if val:
            _STATUS[user.id] = val
        else:
            _STATUS.pop(user.id, None)
    try:                                              # (a network call: not under _LOCK)
        from .broker_orders import _valkey_client
        c = _valkey_client()
        if c is not None:
            if val:
                c.setex(f'fyers-pnl-status:{user.id}', STATUS_SECONDS, json.dumps(val))
            else:
                c.delete(f'fyers-pnl-status:{user.id}')
    except Exception:
        pass


MAX_FAILS_IN_A_ROW = 3           # a run stops after this many failed FYERS calls in a row (the next run retries)


class _GiveUp(Exception):
    """Too many FYERS calls have failed in a row: this run stops; what it has not read is reported unread."""


CHUNK_DAYS = 7                   # a long report range that fails or comes back empty is asked again in pieces this long


def _chunks(a: date, b: date, n: int = CHUNK_DAYS) -> list:
    out = []
    while a <= b:
        e = min(b, a + timedelta(days=n - 1))
        out.append((a, e)); a = e + timedelta(days=1)
    return out


def _read_charges(ask, lo: date, hi: date, pause, suspicious, bo) -> tuple:
    """({day: charges row}, [days whose charges could not be read]). One call per financial year first. Long ranges
    are not verified on a real account, so a range call that FAILS, or comes back EMPTY although `suspicious(a, b)`
    says the range should have something, is asked again in pieces of <= 7 days, and a failing piece day by day.
    `ask` raises _GiveUp after MAX_FAILS_IN_A_ROW failed calls in a row, so an outage costs a few calls, not one per
    day."""
    charges, unread = {}, []
    for a, b in _fy_segments(lo, hi):
        got = None
        try:
            got = ask(bo.fetch_charges_report, from_date=a.isoformat(), to_date=b.isoformat())
        except bo.OrderError:
            got = None
        pause()
        if got or (got is not None and not suspicious(a, b)) or (got is not None and (b - a).days < CHUNK_DAYS):
            charges.update(got)
            continue
        for ca, cb in _chunks(a, b):                  # the whole range failed / looks wrong: shorter ranges
            try:
                charges.update(ask(bo.fetch_charges_report, from_date=ca.isoformat(), to_date=cb.isoformat()))
                pause()
                continue
            except bo.OrderError:
                pause()
            d = ca
            while d <= cb:                            # that piece fails too: its days one by one
                try:
                    charges.update(ask(bo.fetch_charges_report, from_date=d.isoformat(), to_date=d.isoformat()))
                except bo.OrderError:
                    unread.append(d)
                pause()
                d += timedelta(days=1)
    return charges, unread


def refresh(db: Session, user: User, app_id: str, token: str, frm: date, to: date, *, now=None,
            gap: float = CALL_GAP_SECONDS, slot: str = 'all', only=None) -> int:
    """Fetch and store FYERS's figures for the days `wanted` (synchronous; run in the background by
    refresh_async). Returns how many day rows were written. A failed call ends the run; what was stored stays.
    No database transaction is held across a broker call or a pause. A run stops reading older days the moment
    the session opens.

    What a row holds:
      * gross / net are None until FYERS's realised report has the day (an empty reply is "not published yet",
        never a zero); charges is None until the charges report lists the day.
      * A day is FINAL only when it is over, was read after 08:00 on a later day, and the reports agree: the
        charges report lists it with a total above zero, the realised report has rows for it whose P&L adds up to
        its own summary, and the realised report's charges equal the charges report's total.
      * A day NEITHER report lists is final as zero only when the realised report and the trade history for it are
        both empty on two different days, the second no earlier than d+2, and nothing says it was traded: no app
        order filled or closed that day.
      * A final day is read once more a week later; if FYERS's figures have changed they replace the old ones and
        the row says so."""
    from radar.utils import now_ist
    from . import broker_orders as bo
    tick = (lambda: now) if now is not None else now_ist
    now = now or now_ist()
    today = now.date()
    need = wanted(db, user, frm, to, now, slot, only)
    if not need:
        return 0
    lo, hi = min(need), max(need)
    app_days = _app_days(db, user, lo, hi)
    closed_days = _app_days(db, user, lo, hi, intraday_only=True)
    app_ids = _app_order_ids(db, user)
    have = {k: {'gross': r.gross, 'charges': r.charges, 'confirmed': int(r.confirmed or 0), 'zero_seen': r.zero_seen,
                'final': bool(r.final), 'notes': r.notes}
            for k, r in stored(db, user, lo, hi).items()}
    db.rollback()                                     # nothing held while talking to the broker

    def pause():
        if gap:
            time.sleep(gap)

    streak = [0]

    def ask(fn, **kw):
        """One FYERS report call. After MAX_FAILS_IN_A_ROW failures in a row the run gives up (a rejected token or an
        outage must not be asked once per day and per piece, nor keep a run going past its lock)."""
        if streak[0] >= MAX_FAILS_IN_A_ROW:
            raise _GiveUp()
        try:
            out = fn(app_id, token, **kw)
        except bo.OrderError:
            streak[0] += 1
            if streak[0] >= MAX_FAILS_IN_A_ROW:
                raise _GiveUp()
            raise
        streak[0] = 0
        return out

    def suspicious(a, b):                             # an empty reply for a range the app traded in is not believed
        return any(a <= d <= b and d < today for d in app_days)
    wanted_days = len(need)
    try:
        charges, unread = _read_charges(ask, lo, hi, pause, suspicious, bo)
    except _GiveUp:
        _set_status(user, wanted_days, 'FYERS did not answer')
        return 0
    if not charges and (unread or any(d in app_days for d in need if d < today)):
        _set_status(user, len(need), 'FYERS did not return its charges report')
        return 0                                      # nothing readable, or empty for days the app traded: a failed run
    need = [d for d in need if d not in unread]       # a day whose charges could not be read is left for the next run
    failed = [len(unread)]                            # days this run could not read (reported when it ends)

    def done(n):
        _set_status(user, failed[0], 'FYERS did not answer for some days' if failed[0] else '')
        return n

    def can_be_final(d):
        return d < today and (today > d + timedelta(days=1) or now.strftime('%H:%M') >= FINAL_FROM_NEXT_DAY)

    from radar.utils import is_market_day
    prev = today - timedelta(days=1)
    while not is_market_day(prev) and (today - prev).days < 15:
        prev -= timedelta(days=1)

    def is_recent(d):                                 # today and the previous trading day: read at any time
        return d >= prev

    written = 0
    budget = [MAX_REPORT_DAYS_PER_RUN]

    def read_day(d) -> bool:
        """The two (today: three) per-day reads and the row. False = stop the run."""
        nonlocal written
        if budget[0] <= 0:
            return True
        if d != today and only is None and not is_recent(d) and not _bulk_window(tick()):
            return False                              # the session has opened: older days wait for the evening
        budget[0] -= 1
        key = d.isoformat()
        try:
            rep = ask(bo.fetch_realised_report, from_date=key, to_date=key)
            pause()
            th = ask(bo.fetch_trade_history, from_date=key, to_date=key)
            pause()
            tags = {}
            if d == today:
                try:                                  # optional: without it today's fills are matched by order id
                    tags = bo.fetch_tradebook_tags(app_id, token)
                    pause()
                except Exception:
                    tags = {}
        except bo.OrderError:
            return False
        ch = charges.get(key)
        rows = rep['rows']
        actual = ch['total'] if ch is not None else None
        row_sum = round(sum(r['pnl'] for r in rows), 2)
        # An empty realised reply means "not published yet" (today during / just after the session), never a zero.
        gross = None if not rows and not rep['gross'] else (rep['gross'] if rep['gross'] is not None else row_sum)
        fo = round(sum(r['pnl'] for r in rows if not _is_cash(r['segment'])), 2)

        def is_app(t):
            return t['order_id'] in app_ids or str(tags.get(t['order_id']) or '').startswith(('rr', 'sw'))
        prod = {}                                     # stock -> the kinds of product it was traded in that day
        for t in th:
            p = t['product'].lower()
            kind = 'intraday' if p in INTRADAY_PRODUCTS else 'delivery' if p in DELIVERY_PRODUCTS else 'other'
            prod.setdefault(_bare(t['symbol']), set()).add(kind)
        cash_pnl = {}
        for r in rows:
            if _is_cash(r['segment']):
                cash_pnl[_bare(r['symbol'])] = cash_pnl.get(_bare(r['symbol']), 0.0) + r['pnl']
        swing = round(sum(v for k, v in cash_pnl.items() if prod.get(k) == {'delivery'}), 2)
        other = round(sum(v for k, v in cash_pnl.items() if prod.get(k) == {'other'}), 2)
        mixed = sorted(k for k, v in prod.items() if len(v) > 1 and k in cash_pnl)
        manual = [{'symbol': _bare(t['symbol']), 'side': 'BUY' if t['side'] > 0 else 'SELL', 'qty': t['qty'],
                   'price': t['price'], 'time': t['time'],
                   'product': t['product'] if t['product'].lower() in INTRADAY_PRODUCTS + DELIVERY_PRODUCTS
                   else f"Other ({t['product'] or 'unknown'})"}
                  for t in th if t['order_id'] and not is_app(t) and t['product'].lower() not in DELIVERY_PRODUCTS]
        notes = []
        if th.truncated:
            notes.append('trade history cut short: more fills than could be read, the hand-placed list is incomplete')
        if len(manual) > 500:
            notes.append(f'{len(manual)} hand-placed fills; the first 500 are listed')
        if mixed:
            notes.append('traded both intraday and as delivery the same day, so its P&L is not split between them: '
                         + ', '.join(mixed))
        agree = (actual is not None and rep['charges'] is not None and abs(rep['charges'] - actual) <= TOLERANCE)
        adds_up = bool(rows) and rep['gross'] is not None and abs(row_sum - rep['gross']) <= TOLERANCE
        if actual is not None and rep['charges'] is not None and not agree:
            notes.append(f"FYERS's two reports differ on charges ({rep['charges']:.2f} vs {actual:.2f}): provisional")
        if rows and rep['gross'] is not None and not adds_up:
            notes.append(f"FYERS's realised report is incomplete (its rows add up to {row_sum:.2f}, its total says "
                         f"{rep['gross']:.2f}): provisional")
        if rows and agree and adds_up and not (actual > 0):
            notes.append('trades but no charges reported yet: provisional')
        final = 1 if (can_be_final(d) and agree and adds_up and actual > 0) else 0
        old = have.get(key)
        # Two cases the two reports never agree on, however long one waits. Each is accepted only when found the same
        # on two DIFFERENT days, the second at d+2 or later (the rule a zero day follows):
        #   charges only   the charges report lists the day, the realised report never does, and the day's trade
        #                  history shows delivery BUYS and nothing else (which have charges and no realised P&L). A day
        #                  with an intraday fill or any sell must have realised P&L: it waits for the report. Not when an
        #                  intraday app order closed that day either.
        #   charges differ the realised report's charges are LOWER than the charges report's total - an intraday trade
        #                  plus a delivery buy the same day. The charges report's total is the day's charges. (The other
        #                  way round the charges report itself may be incomplete: that stays provisional.)
        n, seen = 0, None
        buys_only = bool(th) and all(t['side'] > 0 and t['product'].lower() in DELIVERY_PRODUCTS for t in th)
        charges_only = (not rows and not rep['gross'] and actual is not None and actual > 0 and d not in closed_days
                        and buys_only)                # the trade history must SHOW it: delivery buys, nothing else
        differ = (bool(rows) and adds_up and actual is not None and actual > 0 and rep['charges'] is not None
                  and rep['charges'] < actual - TOLERANCE)   # only when the realised report counts LESS
        if not final and (charges_only or differ) and not (old and old['final']):
            n = int((old or {}).get('confirmed') or 0)
            if (old or {}).get('zero_seen') != today.isoformat():
                n += 1
            seen = today.isoformat()
            if n >= ZERO_CONFIRMATIONS and (today - d).days >= ZERO_FINAL_AFTER_DAYS and can_be_final(d):
                final = 1
                if charges_only:
                    gross = 0.0
                    notes = [x for x in notes] + ['no realised P&L that day (for example a delivery buy): charges only']
                else:
                    notes = [x for x in notes if 'differ on charges' not in x] + [
                        f"charges are FYERS's charges-report total ({actual:.2f}); its realised report counts "
                        f"{rep['charges']:.2f} - the rest is charges on trades with no realised P&L that day "
                        f"(for example a delivery buy)"]
        vals = dict(
            gross=gross, charges=actual,
            net=(round(gross - actual, 2) if (gross is not None and actual is not None) else None),
            per_symbol=[{**r, 'symbol': _bare(r['symbol'])} for r in rows],
            charges_breakdown={k: v for k, v in (ch or {}).items() if k != 'total'},
            manual_trades=manual[:500], swing_gross=swing, fo_gross=fo, other_gross=other,
            report_charges=rep['charges'], notes='; '.join(notes) or None, confirmed=n, zero_seen=seen, final=final)
        if old and old['final']:
            # A final day read again (the one re-verification a week later, or the user's "Re-read from FYERS"):
            # FYERS's figures replace ours ONLY if this read is itself final quality and differs. A read that is
            # empty or incomplete never turns a correct final day into a hidden zero.
            mark = {} if only is not None else {'reverified': 1}
            if final and (abs((gross or 0.0) - (old['gross'] or 0.0)) > TOLERANCE
                          or abs((actual or 0.0) - (old['charges'] or 0.0)) > TOLERANCE):
                vals['notes'] = '; '.join(x for x in (
                    vals['notes'], f"changed at FYERS since first read (was gross {(old['gross'] or 0.0):.2f}, charges "
                                   f"{(old['charges'] or 0.0):.2f}); re-read {today.isoformat()}") if x)
                _save(db, user, key, dict(vals, **mark), force=True)
            elif mark:
                _save(db, user, key, mark, force=True)
            else:
                _save(db, user, key, {}, force=True)   # (the user's re-read found nothing better: only the read time moves)
        elif gross is None and old and old['gross'] is not None:
            # FYERS answered with nothing where a figure is already stored: the stored figure stays (never None over
            # a number); only what this read does know is updated.
            keep = dict(confirmed=n, zero_seen=seen)
            if actual is not None:
                keep.update(charges=actual, net=round(old['gross'] - actual, 2),
                            charges_breakdown=vals['charges_breakdown'])
            _save(db, user, key, keep)
        else:
            _save(db, user, key, vals)
        written += 1
        return True

    try:
        listed = [d for d in need if d.isoformat() in charges or d == today or have.get(d.isoformat(), {}).get('final')]
        absent = sorted(d for d in need if d not in listed)
        for i, d in enumerate(listed):
            if not read_day(d):
                failed[0] += len(listed) - i              # (a stop for the session opening is not a failure: see below)
                if not _bulk_window(tick()) and only is None and not is_recent(d):
                    failed[0] -= len(listed) - i
                return done(written)
        # Days the charges report does not list, in runs with no listed or traded day between them: ONE range read of
        # each report says whether the whole run is empty.
        blockers = {date.fromisoformat(k) for k in charges} | \
                   {date.fromisoformat(k) for k, v in have.items()
                if (v['gross'] or v['charges'] or str(v['notes'] or '').startswith(POSITIONS_NOTE))} | set(listed)
        spans, cur = [], []
        for d in absent:
            if cur and any(cur[-1] < x < d for x in blockers):
                spans.append(cur); cur = []
            cur.append(d)
        if cur:
            spans.append(cur)
        # (a long run of such days is asked in pieces of <= 7 days: long report ranges are not verified on a real account)
        spans = [piece for span in spans for piece in
                 [span[i:i + CHUNK_DAYS] for i in range(0, len(span), CHUNK_DAYS)]]
        for span in spans:
            if budget[0] <= 0:
                break
            if only is None and not all(is_recent(d) for d in span) and not _bulk_window(tick()):
                break
            a, b = span[0].isoformat(), span[-1].isoformat()
            ranged = None
            try:
                rep = ask(bo.fetch_realised_report, from_date=a, to_date=b)
                pause()
                th = ask(bo.fetch_trade_history, from_date=a, to_date=b, max_pages=1)
                pause()
                ranged = True
            except bo.OrderError:
                ranged = False
            budget[0] -= 1
            kept = any(str((have.get(d.isoformat()) or {}).get('notes') or '').startswith(POSITIONS_NOTE) for d in span)
            if not ranged or rep['rows'] or rep['gross'] or th or kept or any(d in app_days for d in span):
                # the range read failed, or something happened in the run (also: a day FYERS's positions showed trades
                # on, kept as a provisional row - never zeroed): read its days one by one
                for i, d in enumerate(reversed(span)):
                    if not read_day(d):
                        if _bulk_window(tick()) or only is not None or is_recent(d):
                            failed[0] += len(span) - i
                        return done(written)
                continue
            for d in span:
                old = have.get(d.isoformat()) or {}
                n = int(old.get('confirmed') or 0)
                if old.get('zero_seen') != today.isoformat():
                    n += 1                                # one confirmation per calendar day, however many runs
                settled = (n >= ZERO_CONFIRMATIONS and (today - d).days >= ZERO_FINAL_AFTER_DAYS and can_be_final(d))
                zero = 0.0 if settled else None           # not a figure until it is final: nothing to show as "FYERS 0"
                _save(db, user, d.isoformat(), dict(
                    gross=zero, charges=zero, net=zero, per_symbol=[], charges_breakdown={}, manual_trades=[],
                    swing_gross=0.0, fo_gross=0.0, other_gross=0.0, report_charges=None, notes=None, confirmed=n,
                    zero_seen=today.isoformat(), final=1 if settled else 0, reverified=0))   # (the d+7 re-read still happens)
                written += 1
        return done(written)
    except _GiveUp:
        # FYERS has stopped answering: what was stored stays, the rest is reported unread and left for the next run
        _set_status(user, max(1, wanted_days - written), 'FYERS stopped answering')
        return written


def request_reread(db: Session, user: User, day: str) -> str:
    """The user asks for one stored day to be read from FYERS again. Returns 'queued' when a background read was
    started, else why not: 'none' (no such stored day of theirs), 'no_login' (not logged in to FYERS today), 'busy'
    (a read is running or one was asked for in the last minute).

    Nothing about the stored day changes here: it keeps its figures and stays final. The read replaces them only if
    what FYERS answers is itself final quality (see `refresh`), so a request that cannot run, or a read that comes
    back empty, never turns a correct day into a hidden zero."""
    r = db.query(FyersDayPnl).filter(FyersDayPnl.user_id == user.id, FyersDayPnl.day == day).first()
    if r is None:
        return 'none'
    if broker_state(db, user) != 'ok':
        return 'no_login'
    d = date.fromisoformat(day)
    return 'queued' if refresh_async(db, user, d, d, slot='reread', only={d}) else 'busy'


def broker_state(db: Session, user: User) -> str:
    """'ok' | 'no_broker' (no FYERS connection of the user's own) | 'no_login' (not logged in today)."""
    from . import scanners
    try:
        own = scanners._own_broker(db, user)
    except Exception:
        own = None
    if own is None:
        return 'no_broker'
    from .order_engine import _live_creds
    app_id, token = _live_creds(db, user)
    return 'ok' if (app_id and token) else 'no_login'


_UNLOCK_LUA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


def _pod_lock(uid):
    """One run per user across pods when Valkey is there. Returns the lock's TOKEN (ours to release), '' when there
    is no Valkey to ask (nothing to release), or None when another pod holds it. The lock outlives the longest
    possible run and is released when the run ends. Never called while holding _LOCK (it is a network call)."""
    import uuid
    try:
        from .broker_orders import _valkey_client
        c = _valkey_client()
        if c is None:
            return ''
        token = uuid.uuid4().hex
        return token if c.set(f'fyers-pnl-run:{uid}', token, nx=True, ex=LOCK_SECONDS) else None
    except Exception:
        return ''


def _pod_unlock(uid, token) -> None:
    """Release OUR lock: delete it only if it still holds our token (a run that overran its lock must not delete the
    lock another pod has since taken)."""
    if not token:
        return
    try:
        from .broker_orders import _valkey_client
        c = _valkey_client()
        if c is None:
            return
        try:
            c.eval(_UNLOCK_LUA, 1, f'fyers-pnl-run:{uid}', token)
        except Exception:                             # no scripting: compare, then delete (a small race at worst)
            v = c.get(f'fyers-pnl-run:{uid}')
            if (v.decode() if isinstance(v, bytes) else v) == token:
                c.delete(f'fyers-pnl-run:{uid}')
    except Exception:
        pass


def refresh_async(db: Session, user: User, frm: date, to: date, slot: str = 'bulk', only=None) -> bool:
    """Start a background refresh for the user if one is due: none running, none started for this SLOT in the last
    REFRESH_SECONDS, something wanted, today's FYERS login valid. True when a run was started or is running.
    Slots keep the callers from starving each other:
      'recent'  today / the previous trading day only (the Trades page asks for this)
      'bulk'    everything wanted in the range, older days only outside the session (the Insights page)
      'reread'  the days in `only`, asked for by the user."""
    if getattr(user, 'trading_mode', 'paper') != 'live' or getattr(user, 'sim_enabled', 0):
        return False
    uid = user.id
    every = REREAD_SECONDS if slot == 'reread' else REFRESH_SECONDS
    with _LOCK:
        if uid in _RUNNING:
            return True
        if time.monotonic() - _LAST_RUN.get((uid, slot), -1e9) < every:
            return False
    part = 'recent' if slot == 'recent' else 'all'
    if not wanted(db, user, frm, to, None, part, only):
        return False
    try:
        from .order_engine import _live_creds
        app_id, token = _live_creds(db, user)
    except Exception:
        app_id = token = None
    if not (app_id and token):
        return False
    with _LOCK:
        if uid in _RUNNING:
            return True
        _LAST_RUN[(uid, slot)] = time.monotonic()
        _RUNNING.add(uid)                             # ours on this pod ...
    # The cross-pod lock's own token - a separate name on purpose: it must never replace the FYERS access token the
    # thread below reads reports with.
    lock = _pod_lock(uid)                             # ... and across pods (a network call: not under _LOCK)
    if lock is None:
        with _LOCK:
            _RUNNING.discard(uid)
        return False

    def run():
        from .db import SessionLocal
        s = SessionLocal()
        try:
            u = s.get(User, uid)
            if u is not None:
                refresh(s, u, app_id, token, frm, to, slot=part, only=only)
        except Exception as e:                       # never a token or an id in the log: the error type only
            print(f'[fyers-pnl] refresh failed (user {uid}): {type(e).__name__}')
        finally:
            s.close()
            with _LOCK:
                _RUNNING.discard(uid)
            _pod_unlock(uid, lock)
    threading.Thread(target=run, name=f'fyers-pnl-{uid}', daemon=True).start()
    return True


SESSION_OPENS, SESSION_CLOSES = '09:00', '15:30'
POSITIONS_NOTE = "from FYERS positions after the close; FYERS's report not published yet"


def session_day(now=None) -> date:
    """The trading session the live pages are about: TODAY once it is a market day and 09:00 IST has passed, else the
    PREVIOUS market day. So after midnight, before the open, at a weekend or on a holiday the pages still show the
    session that last traded - not an empty new calendar day."""
    from radar.utils import is_market_day, now_ist
    now = now or now_ist()
    d = now.date()
    if is_market_day(d) and now.strftime('%H:%M') >= SESSION_OPENS:
        return d
    d -= timedelta(days=1)
    for _ in range(30):
        if is_market_day(d):
            return d
        d -= timedelta(days=1)
    return d


def in_session_hours(now=None) -> bool:
    """09:00-15:30 IST of a market day: the session is running."""
    from radar.utils import now_ist
    now = now or now_ist()
    return session_day(now) == now.date() and now.strftime('%H:%M') < SESSION_CLOSES


def _is_positions_row(r) -> bool:
    """A provisional row built from FYERS's positions after the close (not from its reports)."""
    return str(getattr(r, 'notes', None) or '').startswith(POSITIONS_NOTE)


def _snap_read_at(snap: dict):
    """When the snapshot was read, as an aware IST time (None if it does not say)."""
    from datetime import timezone
    from radar.utils import IST
    try:
        return datetime.fromisoformat(str(snap['as_of'])).replace(tzinfo=timezone.utc).astimezone(IST)
    except (KeyError, TypeError, ValueError):
        return None


def display_snapshot(snap: dict | None, now=None) -> dict | None:
    """The positions snapshot AS THE CURRENT SESSION'S FYERS FIGURE, or None when it cannot stand for it.
    FYERS's positions are the last session's until FYERS clears them (some time before the next open), so:
      * it must have been read after the session opened (09:00 IST of the session day) - a read from before the open
        still holds the session before;
      * outside session hours an EMPTY list is "no figure" (FYERS has cleared its positions), never a zero for a
        session that traded. Inside session hours an empty list is a true zero."""
    from radar.utils import IST, now_ist
    if not snap:
        return None
    now = now or now_ist()
    sd = session_day(now)
    opened = datetime(sd.year, sd.month, sd.day, 9, 0, tzinfo=IST)
    at = _snap_read_at(snap)
    if at is not None and at < opened:
        return None
    if not in_session_hours(now) and not snap.get('eq_per_symbol'):
        return None
    return snap


def persist_session_snapshot(db: Session, user: User, snap: dict | None, now=None) -> bool:
    """Outside session hours, keep FYERS's positions figure for the session in fyers_day_pnl as a PROVISIONAL row, so
    the pages still show the session's FYERS figure after the login expires or FYERS clears its positions. Never over
    a final row or one whose gross came from FYERS's realised report; the reports replace it when they publish the day
    (`refresh`). True when a row was written."""
    from radar.utils import now_ist
    now = now or now_ist()
    if in_session_hours(now) or display_snapshot(snap, now) is None:
        return False
    per = snap.get('eq_per_symbol') or {}
    if not per:
        return False
    try:
        gross = round(float(snap['eq_realized']) + float(snap.get('eq_unrealized') or 0.0), 2)
        rows = [{'symbol': k, 'pnl': round(float(v.get('realized') or 0.0) + float(v.get('unrealized') or 0.0), 2),
                 'realized': round(float(v.get('realized') or 0.0), 2),
                 'unrealized': round(float(v.get('unrealized') or 0.0), 2), 'src': 'positions'}
                for k, v in sorted(per.items())]
    except (KeyError, TypeError, ValueError):
        return False
    key = session_day(now).isoformat()
    r = db.query(FyersDayPnl).filter(FyersDayPnl.user_id == user.id, FyersDayPnl.day == key).first()
    if r is not None:
        if r.final or (r.gross is not None and not _is_positions_row(r)):
            return False                              # FYERS's report already has the day: that stands
        if _is_positions_row(r) and r.gross == gross and (r.per_symbol or []) == rows:
            return False                              # nothing new: no write per page refresh
    charges = r.charges if r is not None else None
    return _save(db, user, key, dict(
        gross=gross, charges=charges, net=(round(gross - charges, 2) if charges is not None else None),
        per_symbol=rows, manual_trades=[], swing_gross=0.0, fo_gross=0.0, other_gross=0.0, notes=POSITIONS_NOTE,
        final=0), touch=False)                        # (not a report read: the reports are still asked for on time)


_SNAP_AT: dict = {}              # user id -> monotonic time of the last on-demand positions read started here
SNAP_EVERY = 600                 # seconds between such reads per user (the page shows a figure for 15 minutes)
PAGE_READS = True                # the test suite switches this off so no test ever starts a real broker read


def warm_snapshot_async(db: Session, user: User) -> bool:
    """The Trades/Insights pages show FYERS's own figure for the current session from the positions snapshot. In market hours the
    order engine keeps that snapshot fresh; outside them nobody reads FYERS, so after the close the page fell back to
    "app trades only" although FYERS still serves today's positions until the next morning. When a live user's page
    finds NO snapshot, this reads positions ONCE in the background (at most every 10 minutes per user) so the next
    refresh of the page shows FYERS's figure. One governed, read-only call; any failure just leaves the page as it is.
    Returns True when a read was started."""
    if not PAGE_READS:
        return False
    if getattr(user, 'trading_mode', 'paper') != 'live' or getattr(user, 'sim_enabled', 0):
        return False
    # At any time of day: after midnight and before the open FYERS still lists the last session's positions, which is
    # the session the pages show then (session_day). What the read may stand for is decided by display_snapshot.
    uid = user.id
    with _LOCK:
        if time.monotonic() - _SNAP_AT.get(uid, -1e9) < SNAP_EVERY:
            return False
    try:
        from .order_engine import _live_creds
        app_id, access = _live_creds(db, user)
    except Exception:
        app_id = access = None
    if not (app_id and access):
        return False
    with _LOCK:
        if time.monotonic() - _SNAP_AT.get(uid, -1e9) < SNAP_EVERY:
            return False
        _SNAP_AT[uid] = time.monotonic()

    def run():
        try:
            from .broker_orders import broker_pnl_snapshot
            broker_pnl_snapshot(app_id, access)          # stores the figure the pages display (with its as-of time)
        except Exception as e:                           # never a token or an id in the log: the error type only
            print(f'[fyers-pnl] positions read for the page failed (user {uid}): {type(e).__name__}')
    threading.Thread(target=run, name=f'fyers-snap-{uid}', daemon=True).start()
    return True


def is_running(user: User) -> bool:
    with _LOCK:
        return user.id in _RUNNING


APP_GROUPS = (('auto', 'ORB'), ('auto_smc', 'SMC'), ('signal', 'Signal'), ('manual', 'Manual (app)'),
              ('fyers', 'FYERS (managed)'))


def day_view(db: Session, user: User, frm: date, to: date, *, today_snapshot: dict | None = None,
             open_gross: float = 0.0, now=None, session: date | None = None) -> dict:
    """What Insights shows for a LIVE account: per day FYERS's gross / charges / net next to the app rows' gross,
    and the per-strategy groups, which add up to FYERS's total:
      app groups          the app's own intraday rows (gross)
      Swing (delivery)    FYERS's realised P&L on stocks traded only as delivery that day
      F&O                 FYERS's realised P&L outside the equity cash segment
      Other products      stocks traded only in a product the app does not know
      Manual (FYERS)      the rest: FYERS's gross - the above - app rows. On a day with no hand-placed fill found the
                          rest is shown as an unexplained difference instead.
    Past days come from FYERS's reports (every trade on the account that day). TODAY comes from the engine's positions
    snapshot while there is one (intraday equity only, realised + unrealised) and is labelled so. A day FYERS's
    realised report has not published yet has NO FYERS gross (source 'app', `pending`): the app's own figure stands,
    labelled as the app's. Days with nothing on them are left out. Makes no broker call."""
    from datetime import timezone
    from radar.utils import IST, now_ist
    now = now or now_ist()
    today = now.date()
    frm = max(frm, today - timedelta(days=MAX_DAYS))
    have = stored(db, user, frm, to)
    app: dict = {}                                    # day -> {source: [gross, trades]}
    for o in db.query(Order).filter(Order.user_id == user.id, Order.mode == 'live', Order.sim == 0,
                                    Order.status == 'closed').all():
        if o.closed_at is None:
            continue
        d = (o.closed_at if o.closed_at.tzinfo else o.closed_at.replace(tzinfo=timezone.utc)).astimezone(IST).date()
        if not (frm <= d <= to):
            continue
        g = o.gross_pnl if o.gross_pnl is not None else (o.pnl or 0.0)
        cell = app.setdefault(d.isoformat(), {}).setdefault(o.source or 'manual', [0.0, 0])
        cell[0] += g; cell[1] += 1
    # The positions snapshot is the current SESSION's figure (`session`: the last trading day until the next one
    # opens), never a new calendar day's that has not traded yet.
    tkey = (session or today).isoformat()
    live = bool(today_snapshot and today_snapshot.get('eq_realized') is not None)
    days = []
    for key in sorted(set(have) | set(app) | ({tkey} if live else set())):
        r = have.get(key)
        app_gross = round(sum(v[0] for v in app.get(key, {}).values()), 2)
        row = {'day': key, 'app_gross': app_gross, 'app_trades': sum(v[1] for v in app.get(key, {}).values()),
               'gross': None, 'charges': None, 'net': None, 'final': False, 'source': 'app', 'manual_fills': 0,
               'swing_gross': 0.0, 'fo_gross': 0.0, 'other_gross': 0.0}
        if key == tkey and live:
            # Today: the engine's positions snapshot (intraday equity, realised + unrealised, before charges).
            row.update(gross=round(float(today_snapshot['eq_realized']) + float(today_snapshot.get('eq_unrealized') or 0.0), 2),
                       source='fyers_live', as_of=today_snapshot.get('as_of'))
            row['app_gross'] = round(app_gross + float(open_gross or 0.0), 2)     # open app positions marked too
            if r is not None and r.charges is not None:
                row['report_charges'] = r.charges     # FYERS's charges report already has today
        elif r is not None and r.gross is not None:
            row.update(gross=r.gross, charges=r.charges, net=r.net, final=bool(r.final), source='fyers',
                       manual_fills=len(r.manual_trades or []), swing_gross=float(r.swing_gross or 0.0),
                       fo_gross=float(r.fo_gross or 0.0), other_gross=float(r.other_gross or 0.0), notes=r.notes)
            if _is_positions_row(r):
                row['positions'] = True               # from FYERS's positions after the close: provisional
            if not row['app_trades'] and not r.gross and not r.charges:
                continue                              # nothing happened that day: not shown
        elif r is not None:
            # Read, but FYERS's realised report has not published the day: no FYERS gross. The charges (if its
            # charges report already lists them) are shown; the app's own figure stands.
            if not row['app_trades'] and r.charges is None:
                continue
            row.update(charges=r.charges, pending=True, stored=True)
        days.append(row)
    groups = {label: {'group': label, 'gross': 0.0, 'trades': 0} for _, label in APP_GROUPS}
    manual = {'group': 'Manual (FYERS)', 'gross': 0.0, 'fills': 0, 'days': 0}
    extra = {'swing_gross': {'group': 'Swing (delivery)', 'gross': 0.0}, 'fo_gross': {'group': 'F&O', 'gross': 0.0},
             'other_gross': {'group': 'Other products', 'gross': 0.0}}
    diff = {'group': 'Unexplained difference', 'gross': 0.0, 'days': 0}
    labels = dict(APP_GROUPS)
    fy_total = 0.0
    covered = 0
    for row in days:
        if row['gross'] is None:
            continue                                  # no FYERS figure for the day: left out of the reconciliation
        covered += 1
        fy_total += row['gross']
        for src, (g, n) in app.get(row['day'], {}).items():
            cell = groups[labels.get(src, 'Manual (app)')]
            cell['gross'] += g; cell['trades'] += n
        if row['source'] == 'fyers_live' and open_gross:
            groups.setdefault('Open app positions', {'group': 'Open app positions', 'gross': 0.0, 'trades': 0})
            groups['Open app positions']['gross'] += float(open_gross)
        split = 0.0
        for k, cell in extra.items():
            cell['gross'] += row[k]; split += row[k]
        rest = round(row['gross'] - split - row['app_gross'], 2)
        row['manual_gross'] = rest
        if row['source'] == 'fyers' and not row['manual_fills'] and not row.get('positions'):
            diff['gross'] += rest; diff['days'] += 1 if abs(rest) >= 0.01 else 0
            row['manual_kind'] = 'difference'
        else:
            manual['gross'] += rest; manual['fills'] += row['manual_fills']; manual['days'] += 1
            row['manual_kind'] = 'manual'
    out = [dict(v, gross=round(v['gross'], 2)) for v in groups.values() if v['trades'] or abs(v['gross']) >= 0.01]
    out += [dict(v, gross=round(v['gross'], 2)) for v in extra.values() if abs(v['gross']) >= 0.01]
    out.append(dict(manual, gross=round(manual['gross'], 2)))
    if abs(diff['gross']) >= 0.01:
        out.append(dict(diff, gross=round(diff['gross'], 2)))
    fin = [r for r in days if r['source'] == 'fyers' and r['charges'] is not None]
    return {'days': days, 'groups': out, 'total_gross': round(fy_total, 2), 'days_covered': covered,
            'charges_actual': round(sum(r['charges'] for r in fin), 2), 'charges_days': len(fin),
            'net_actual': round(sum(r['net'] for r in fin), 2),
            'gross_actual': round(sum(r['gross'] for r in fin), 2),
            'fetching': is_running(user), 'pending_days': (pending := len(wanted(db, user, frm, to, now))),
            # what the last run could not read from FYERS - not once nothing is left to read (another run got it)
            'unread': run_status(user) if pending else {}}


def today_row(db: Session, user: User, now=None, day: date | None = None) -> dict | None:
    """The stored row for the current session (or `day`), for the Trades page - only what FYERS has actually said:
    `gross` and `net` are None until there is a figure for the day, `charges` is None until its charges report lists
    it. `source` says where the gross is from: 'report' (FYERS's realised P&L report) or 'positions' (FYERS's positions
    read after the close: provisional until the report is published; then `realized` / `unrealized` are given too).
    None when nothing is stored."""
    key = (day or session_day(now)).isoformat()
    r = db.query(FyersDayPnl).filter(FyersDayPnl.user_id == user.id, FyersDayPnl.day == key).first()
    if r is None or (r.gross is None and r.charges is None):
        return None
    has_rows = bool(r.per_symbol) and r.gross is not None
    out = {'day': key, 'gross': r.gross if has_rows else None, 'charges': r.charges,
           'net': r.net if (has_rows and r.charges is not None) else None, 'final': bool(r.final),
           'source': 'positions' if _is_positions_row(r) else 'report',
           'fetched_at': r.fetched_at.isoformat() if r.fetched_at else None}
    if out['source'] == 'positions' and has_rows:
        out['realized'] = round(sum(float(x.get('realized') or 0.0) for x in r.per_symbol), 2)
        out['unrealized'] = round(sum(float(x.get('unrealized') or 0.0) for x in r.per_symbol), 2)
    return out


def manual_trades(db: Session, user: User, day: str) -> list:
    r = db.query(FyersDayPnl).filter(FyersDayPnl.user_id == user.id, FyersDayPnl.day == day).first()
    return list(r.manual_trades or []) if r is not None else []
