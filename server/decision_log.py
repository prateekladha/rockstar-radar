"""Decision log - PURE RECORDING of what the engine offered, what the owner did with it and how it ended, each
with the market/engine context of that moment (table `decision_log`, model `DecisionLog`). It exists so the
owner's trading can be studied and modelled later. Nothing in the engine or the UI reads it.

THE ONE RULE: recording can never change a trade, and never makes one wait. Every function here swallows every
error, and a caller only ever puts plain values on a bounded in-memory queue:

  * ONE daemon thread ("decision-log", started on first use, restarted if it ever dies, fresh after a fork)
    does everything slow: the scanner reads for the context of a web decision, and every insert (its own short
    session per row). No insert and no scanner read runs on an engine pass or on a web request. If the queue is
    full (2,000 jobs) new rows are dropped with a complaint; rows still queued when the process ends are lost.
  * `record(db, ...)`  - the row is only REMEMBERED on the caller's session and handed to the writer right after
    the caller's own commit succeeds. The caller's session is never flushed and gets no extra statement. A
    record made in a transaction (or savepoint) that is rolled back is dropped with it - the log then says only
    what really happened (a fill the engine undid is not logged as a fill).
  * `record(None, ...)` - handed to the writer at once.
  * the web hooks (`before` / `after`) cost a request two primary-key reads of the order's columns (one before,
    one after the handler) and a put on the queue. WHAT THIS STILL ADDS IN FRONT OF A BROKER CALL: `before` runs
    its one column read ahead of the handler (so ahead of Confirm's / a manual order's broker call), and in the
    engine a commit that carries records does a dictionary copy and a `put_nowait` (microseconds).
  * The context of a web decision is therefore read a moment AFTER the tap, by the writer: `context_delay_ms`
    says how long after, and `price` / `context.last_price` are of that moment.
  * In-memory SQLite (one shared connection - the unit tests) cannot be written from a second thread, so there
    the same job runs inline in the caller (`_inline`); `set_sync()` forces either mode, `flush()` waits.

No broker calls. In the order engine nothing is fetched for the log - it records what that pass already holds.

KINDS and what `data` holds
  ticket_shown      the engine prepared a semi ticket (status awaiting) or placed an auto order: the ticket as
                    prepared (side, qty, entry, stop, target, order_type, risk_inr, margin_used, exec_mode,
                    status), `signal` = the ORB radar row / SMC opportunity it was made from, `account`
                    (slots_left, committed_margin).
  ticket_confirmed  the owner tapped Confirm and it was accepted.            \\  secs_since_shown, price,
  ticket_refused    Confirm was refused: `message` is the rule that refused. |  the ticket as it stands,
  ticket_skipped    the owner tapped Skip.                                   /  `context`
  ticket_withdrawn  the engine cancelled an unconfirmed ticket: `reason`, secs_since_shown, `signal`.
  ticket_edit       stop / target / qty / entry / order_type changed on an awaiting ticket   \\ field, old, new,
  order_edit        the same on a working (pending) order or an open position                / price, `context`
  manual_order      an order placed from the platform's form: `form` (every value sent), status, `context`.
  order_close       the owner tapped Close on a position (`ok`, `message` when refused,
                    `unrealized_at_context`), `context`.
  order_cancel      the owner tapped Cancel on a working order (`ok`, `message`), `context`.
  fyers_adopt       a position opened in the FYERS app, taken over by the platform: qty, avg price, the stop /
                    target it got, `entry_fills` + `user_orders` (the order-book entries the engine holds).
  fyers_merge       shares added in the FYERS app, merged into a platform position (also at its close).
  fill              an entry filled: price, qty, time.
  exit              a row closed: price, qty, reason, pnl (+ gross, charges, R, booked part, held seconds).

CONTEXT (`data.context`) - on the owner's ACTIVE decisions:
  orb          the ORB radar row for the stock at that moment (state, side, entry/stop/target, rvol, vwap_proxy,
               score, net_rr, orh/orl, reason, decision, ...) or None
  smc          the SMC opportunity (score, zone, trade plan, structure_break, confluence, ...) or None
  auto_verdict {strategy: {side, code, reason}} - why the engine did / did not trade it today
  last_price, since_open_sec, orb_readable, smc_readable
What each path can see:
  * web requests (confirm, skip, edits, manual order, close, cancel): ONE `scanners.radar_state` and ONE
    `scanners.smc_state` read, made by the writer thread (never on the request). Both strategies' context is
    captured, `context_delay_ms` after the decision.
  * engine, ticket_shown / ticket_withdrawn: only the signal of the ticket's OWN strategy (the row the engine
    is acting on). The ORB pass does not hold SMC state and the SMC pass holds no ORB rows; none is fetched.
  * engine, fyers_adopt / fyers_merge: the book-sync pass holds FYERS's order book and positions but no radar
    state, so `context.orb` / `context.smc` are None there (`context.radar` says why); the last price is
    FYERS's own for an adoption and is not known for a merge.
  * fill / exit: no context (they are outcomes, not decisions) - join them to the decision by order_id.

NOT recorded (yet): what the owner does to a platform position inside the FYERS app after it is on the book (moving
its stop there, selling part of it there - only the final exit shows it), the engine's own stop/target moves
(breakeven, SMC dynamic target), refused edits / refused manual orders, and the swing book (SwingOrder).
"""
from __future__ import annotations

import atexit
import json
import math
import os
import queue
import threading
import time
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import event, inspect as sa_inspect
from sqlalchemy.orm import Session, object_session

KINDS = ('ticket_shown', 'ticket_confirmed', 'ticket_skipped', 'ticket_withdrawn', 'ticket_refused',
         'ticket_edit', 'order_edit', 'manual_order', 'order_close', 'order_cancel',
         'fyers_adopt', 'fyers_merge', 'fill', 'exit')

_BUF = 'decision_log_buffer'          # session.info key: records waiting for that session's commit
_HOOKED = 'decision_log_hooked'
_STRATEGY = {'auto': 'orb', 'auto_smc': 'smc', 'fyers': 'fyers'}
_EDIT_FIELDS = ('stop', 'target', 'qty', 'entry', 'order_type')
_SESSION_OPEN = (9, 15)               # NSE continuous session, IST
_COMPLAINED: dict = {}


def _complain(where: str, e: Exception) -> None:
    """One line per minute per place: a broken log must be visible, never noisy, never fatal."""
    try:
        now = time.monotonic()
        if now - _COMPLAINED.get(where, -1e9) >= 60:
            _COMPLAINED[where] = now
            print(f'[decision-log] {where} skipped (non-critical): {type(e).__name__}: {str(e)[:200]}')
    except Exception:
        pass


# ---------------------------------------------------------------------------------------------- values

def _slim(v, depth: int = 0):
    """A JSON-safe, size-bounded copy of anything the engine holds (radar rows, plans, order-book entries)."""
    if v is None or isinstance(v, (bool, int)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, str):
        return v[:500]
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if depth >= 6:
        return None
    if isinstance(v, dict):
        return {str(k)[:60]: _slim(x, depth + 1) for k, x in list(v.items())[:80]}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [_slim(x, depth + 1) for x in list(v)[:40]]
    return str(v)[:200]


def _bare(sym) -> str:
    from .watchpins import bare
    return bare(str(sym or ''))


def _now_ist():
    import radar.utils as _ru          # looked up at call time (tests patch radar.utils.now_ist)
    return _ru.now_ist()


def _since_open(now=None):
    try:
        now = now or _now_ist()
        return int((now - now.replace(hour=_SESSION_OPEN[0], minute=_SESSION_OPEN[1], second=0,
                                      microsecond=0)).total_seconds())
    except Exception:
        return None


def _secs(later, earlier):
    try:
        return round((later - earlier).total_seconds(), 1) if (later and earlier) else None
    except Exception:
        return None


def _oid(order):
    """The row's id WITHOUT touching its session (no flush, no load): None until the row has been inserted."""
    if order is None:
        return None
    try:
        ident = sa_inspect(order).identity
        return ident[0] if ident else None
    except Exception:
        return getattr(order, 'id', None)      # not a mapped object


def _ticket(o) -> dict:
    """The order as it stands: the full ticket and its rupee risk."""
    risk = None
    try:
        ref = o.fill_price if o.fill_price is not None else o.entry
        if ref and o.stop and o.qty:
            risk = round(abs(float(ref) - float(o.stop)) * int(o.qty), 2)
    except Exception:
        risk = None
    return {'side': o.side, 'qty': o.qty, 'entry': o.entry, 'stop': o.stop, 'target': o.target,
            'order_type': o.order_type, 'status': o.status, 'source': o.source, 'risk_inr': risk,
            'margin_used': o.margin_used, 'fill_price': o.fill_price}


# ---------------------------------------------------------------------------------------------- writer
#
# ONE daemon thread writes the log. Callers only put plain dicts on a bounded queue (put_nowait): no insert, no
# scanner read and no wait ever happens on an engine pass or a web request. Queue full -> the rows are dropped.

_QMAX = 500                           # jobs waiting; beyond this new rows are dropped (and complained about)
_DATA_MAX_BYTES = 32_000              # one row's JSON; above it the bulky parts are replaced by a stub
_STATS = {'queued': 0, 'written': 0, 'dropped': 0, 'failed': 0}
_W: dict = {'q': None, 'thread': None, 'pid': None}
_W_LOCK = threading.Lock()
_SYNC = None                          # None = automatic (see _inline); True / False = forced (tests)


def set_sync(value) -> None:
    """True: do the worker's job inline in the caller (tests). False: always the thread. None: automatic."""
    global _SYNC
    _SYNC = value


def _inline(bind) -> bool:
    """Automatic rule: a database whose pool gives every caller the SAME connection (in-memory SQLite: StaticPool /
    SingletonThreadPool - the unit tests) cannot be written from another thread, so the job is done inline there.
    Every real database (Oracle, Postgres, a SQLite file) goes through the thread."""
    if _SYNC is not None:
        return bool(_SYNC)
    try:
        from sqlalchemy.pool import SingletonThreadPool, StaticPool
        return isinstance(getattr(bind, 'pool', None), (StaticPool, SingletonThreadPool))
    except Exception:
        return False


def _cap(data: dict) -> dict:
    """Bound one row's size: above the cap the bulky parts (signal / context / order-book lists) become stubs."""
    try:
        n = len(json.dumps(data, allow_nan=False))
        if n <= _DATA_MAX_BYTES:
            return data
        data = dict(data)
        for k in ('context', 'signal', 'user_orders', 'entry_fills', 'added_fills', 'note'):
            if k in data and data[k] is not None:
                data[k] = {'truncated': True}
        data['truncated_bytes'] = n
        if len(json.dumps(data, allow_nan=False)) > _DATA_MAX_BYTES:
            data = {'truncated': True, 'truncated_bytes': n, 'keys': sorted(data)[:60]}
        return data
    except Exception:
        return {'truncated': True}


def _insert(bind, rec: dict) -> None:
    """One row, its own short session."""
    from .models import DecisionLog
    with Session(bind=bind, autoflush=False, expire_on_commit=False) as s:
        s.add(DecisionLog(at=rec['at'], day=rec['day'], user_id=rec['user_id'], order_id=rec['order_id'],
                          symbol=rec['symbol'], strategy=rec['strategy'], kind=rec['kind'], mode=rec['mode'],
                          sim=rec['sim'], data=_cap(rec['data'])))
        s.commit()


def _read_context(bind, want: dict) -> dict:
    """The worker's context read for a web decision: its own session, the user by id."""
    from .models import User
    started = time.monotonic()
    with Session(bind=bind, autoflush=False, expire_on_commit=False) as s:
        user = s.get(User, want['user_id'])
        s.commit()                 # give the connection back: none is held while the scanner is being asked
        ctx = context(s, user, want['symbol']) if user is not None else None
    if ctx is None:
        ctx = {'orb': None, 'smc': None, 'error': 'user not found'}
    return {'context': _slim(ctx), 'price': ctx.get('last_price'),
            # how long after the decision the scanner was asked: the context is of THAT moment, not the tap's
            'context_delay_ms': int(max(0.0, started - want['t0']) * 1000)}


def _process(job: dict) -> None:
    """Everything slow, away from the caller: the context read (web decisions only), then one insert per record -
    a row that fails is skipped and the others are still written."""
    bind, recs = job['bind'], job['recs']
    if job.get('ctx'):
        try:
            got = _read_context(bind, job['ctx'])
        except Exception as e:
            _complain('context', e)
            got = {'context': {'orb': None, 'smc': None, 'error': type(e).__name__}, 'price': None,
                   'context_delay_ms': None}
        for rec in recs:
            unreal = rec.pop('unreal', None)
            rec['data'] = {**rec['data'], **got}
            if unreal and got.get('price'):
                basis, qty, sign = unreal
                rec['data']['unrealized_at_context'] = round((float(got['price']) - basis) * qty * sign, 2)
    for rec in recs:
        try:
            _insert(bind, rec)
            _STATS['written'] += 1
        except Exception as e:
            _STATS['failed'] += 1
            _complain('write', e)


def _run(q) -> None:
    while True:
        job = q.get()
        try:
            _process(job)
        except BaseException as e:          # nothing - not even SystemExit - ends the writer or reaches a caller
            _complain('worker', e)
        finally:
            q.task_done()


def _queue():
    """The queue and its thread, started on first use and again after a fork or if the thread ever died."""
    pid = os.getpid()
    t = _W['thread']
    if _W['pid'] != pid or _W['q'] is None or t is None or not t.is_alive():
        with _W_LOCK:
            t = _W['thread']
            if _W['pid'] != pid or _W['q'] is None:
                _W['q'], _W['pid'], t = queue.Queue(maxsize=_QMAX), pid, None     # a forked child starts clean
            if t is None or not t.is_alive():
                t = threading.Thread(target=_run, args=(_W['q'],), name='decision-log', daemon=True)
                _W['thread'] = t
                t.start()
    return _W['q']


def _submit(bind, recs: list, ctx: dict | None = None) -> None:
    """Hand records to the writer. Returns at once; never raises; drops when the queue is full."""
    try:
        if not recs or bind is None:
            return
        job = {'bind': bind, 'recs': recs, 'ctx': ctx}
        if _inline(bind):
            _process(job)
            return
        try:
            _queue().put_nowait(job)
            _STATS['queued'] += len(recs)
        except queue.Full:
            _STATS['dropped'] += len(recs)
            _complain('queue full', RuntimeError(f'{len(recs)} row(s) dropped'))
    except Exception as e:
        _complain('submit', e)


def flush(timeout: float = 5.0) -> bool:
    """Wait until everything queued so far is written (tests; best-effort at process exit). True when drained."""
    q = _W['q']
    if q is None or _W['pid'] != os.getpid():
        return True
    deadline = time.monotonic() + timeout
    with q.all_tasks_done:
        while q.unfinished_tasks:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            q.all_tasks_done.wait(left)
    return True


atexit.register(lambda: flush(2.0))       # best-effort: rows still queued when the process ends are lost


def _plain(rec: dict) -> dict:
    """The record as the worker gets it: plain values only - the order id resolved, no ORM object, no session."""
    out = {k: v for k, v in rec.items() if k not in ('order', 'durable', 'imap', 'sp')}
    if out['order_id'] is None:
        out['order_id'] = _oid(rec.get('order'))
    return out


def _in_savepoint(rec: dict, tx) -> bool:
    sp = rec.get('sp')
    while sp is not None:
        if sp is tx:
            return True
        sp = getattr(sp, 'parent', None)
    return False


def _after_commit(session) -> None:
    try:
        if session.in_nested_transaction():
            return                          # a savepoint was released: the real commit has not happened yet
        recs = session.info.pop(_BUF, None)
        if recs:
            # A record remembered before the session was CLOSED (close() swaps the identity map) belongs to work
            # that was abandoned, not to this commit - e.g. recorded with no transaction open, then closed.
            live = [r for r in recs if r.get('durable') or r.get('imap') is session.identity_map]
            _submit(session.get_bind(), [_plain(r) for r in live])
    except Exception as e:
        _complain('after-commit', e)


def _after_soft_rollback(session, previous_transaction) -> None:
    """A savepoint was rolled back: what was recorded inside it did not happen."""
    try:
        if previous_transaction.nested and session.info.get(_BUF):
            session.info[_BUF] = [r for r in session.info[_BUF]
                                  if r.get('durable') or not _in_savepoint(r, previous_transaction)]
    except Exception:
        pass


def _after_transaction_end(session, transaction) -> None:
    """The caller's transaction ended. After a commit the buffer is already empty; after a rollback / close what
    is left was never committed, so it is dropped - except records of things that were ALREADY committed when
    they were recorded (`durable`), which wait for this session's next commit."""
    try:
        if transaction.parent is None and session.info.get(_BUF):
            session.info[_BUF] = [r for r in session.info[_BUF] if r.get('durable')]
    except Exception:
        pass


def _hook(db: Session) -> None:
    if not db.info.get(_HOOKED):
        event.listen(db, 'after_commit', _after_commit)
        event.listen(db, 'after_soft_rollback', _after_soft_rollback)
        event.listen(db, 'after_transaction_end', _after_transaction_end)
        db.info[_HOOKED] = True


def _build(*, user_id, kind, order=None, symbol=None, strategy=None, data=None, at=None) -> dict:
    src = getattr(order, 'source', None) if order is not None else None
    rec = {
        'at': at or datetime.utcnow(),
        'day': _now_ist().date().isoformat(),
        'user_id': int(user_id),
        'order': order, 'order_id': _oid(order),
        'symbol': _bare(symbol if symbol is not None else getattr(order, 'symbol', None))[:40] or None,
        'strategy': strategy or _STRATEGY.get(src, 'manual'),
        'kind': str(kind)[:24],
        'mode': (getattr(order, 'mode', None) or 'paper') if order is not None else None,
        'sim': 1 if (order is not None and getattr(order, 'sim', 0)) else 0,
        'data': _cap(_slim(data or {})),
    }
    json.dumps(rec['data'], allow_nan=False)       # anything unserialisable fails HERE, inside the caller's try
    return rec


def _emit(db, *, durable: bool = False, **fields) -> None:
    rec = _build(**fields)
    if db is None:
        from .db import engine
        _submit(engine, [_plain(rec)])
    elif isinstance(db, Session):
        _hook(db)
        rec.update(durable=durable, imap=db.identity_map, sp=db.get_nested_transaction())
        db.info.setdefault(_BUF, []).append(rec)
    # anything else (a test double) is not a database: nothing is written


def record(db, *, user_id, kind, order=None, symbol=None, strategy=None, data=None, at=None) -> None:
    """Record one decision. NEVER raises, never touches the caller's transaction, never waits.

    `db` = the caller's session: the row is handed to the writer thread right after that session's next commit,
    and dropped if the transaction (or the savepoint it was recorded in) is rolled back instead. `db` = None:
    handed over at once. `order` supplies order_id, symbol, strategy (from its source), mode and sim;
    `symbol` / `strategy` override them."""
    try:
        _emit(db, user_id=user_id, kind=kind, order=order, symbol=symbol, strategy=strategy, data=data, at=at)
    except Exception as e:
        _complain(f'record {kind}', e)


# ---------------------------------------------------------------------------------------------- engine hooks

def ticket_shown(db, user, order, exec_mode=None, signal=None, account=None) -> None:
    """order_engine._place_auto_order: a semi ticket was prepared / an auto order was placed. `signal` is the
    radar row (ORB) or opportunity (SMC) the engine built it from - the other strategy's state is not held on
    that pass and is not fetched."""
    try:
        if order is None:
            return
        sig = signal if isinstance(signal, dict) else None
        data = {**_ticket(order), 'exec_mode': exec_mode, 'note': order.note, 'signal': sig, 'account': account,
                'last_price': (sig or {}).get('price'), 'since_open_sec': _since_open()}
        # A row that already has its id here was committed by _place_auto_order itself (semi / live): the ticket
        # exists whatever becomes of the rest of the pass, so its record survives a later rollback.
        _emit(db, user_id=user.id, kind='ticket_shown', order=order, data=data, durable=_oid(order) is not None)
    except Exception as e:
        _complain('ticket_shown', e)


def ticket_withdrawn(db, order, why, cache=None) -> None:
    """order_engine._expire_awaiting: the engine cancelled an unconfirmed ticket. `cache` is the radar rows
    `_signal_still_valid` loaded on this pass ({(user_id, source): {bare symbol: row}}), when it loaded any."""
    try:
        row = ((cache or {}).get((order.user_id, order.source)) or {}).get(_bare(order.symbol))
        row = row if isinstance(row, dict) else None
        data = {**_ticket(order), 'reason': str(why or '').strip(' []'),
                'secs_since_shown': _secs(datetime.utcnow(), order.created_at), 'signal': row,
                'last_price': (row or {}).get('price'), 'since_open_sec': _since_open()}
        data['status'] = 'cancelled'
        record(db, user_id=order.user_id, kind='ticket_withdrawn', order=order, data=data)
    except Exception as e:
        _complain('ticket_withdrawn', e)


def on_fill(order) -> None:
    """An entry filled (paper fill, live order-book fill, live order push). Uses the session the row is in."""
    try:
        db = object_session(order)
        if db is None:
            return
        record(db, user_id=order.user_id, kind='fill', order=order, data={
            'price': order.fill_price, 'qty': order.qty, 'time': order.filled_at, 'side': order.side,
            'entry': order.entry, 'stop': order.stop, 'target': order.target, 'order_type': order.order_type,
            'secs_since_created': _secs(order.filled_at, order.created_at)})
    except Exception as e:
        _complain('fill', e)


def on_exit(order) -> None:
    """A row was closed (order_engine.mark_closed - every close goes through it)."""
    try:
        db = object_session(order)
        if db is None:
            return
        record(db, user_id=order.user_id, kind='exit', order=order, data={
            'price': order.exit_price, 'qty': order.qty, 'reason': order.exit_reason, 'pnl': order.pnl,
            'gross_pnl': order.gross_pnl, 'charges': order.charges, 'result_r': order.result_r,
            'side': order.side, 'fill_price': order.fill_price, 'stop': order.stop, 'init_stop': order.init_stop,
            'target': order.target, 'booked_qty': order.booked_qty, 'booked_pnl': order.booked_pnl,
            'time': order.closed_at, 'held_sec': _secs(order.closed_at, order.filled_at), 'note': order.note})
    except Exception as e:
        _complain('exit', e)


def _book_rows(book, sym, ids=None) -> list:
    """The owner's OWN order-book entries for a stock (not the platform's rr<id> orders), or exactly `ids`."""
    from .order_engine import _app_tagged
    out = []
    for bid, v in (book or {}).items():
        if not isinstance(v, dict):
            continue
        if ids is not None:
            if bid not in ids:
                continue
        elif _bare(v.get('symbol')) != sym or _app_tagged(v.get('tag')):
            continue
        out.append({'id': bid, **{k: v.get(k) for k in ('side', 'qty', 'filled_qty', 'status', 'traded_price',
                                                         'limit_price', 'stop_price', 'type', 'product',
                                                         'placed_at')}})
    return out[:30]


_NO_RADAR = 'not loaded on the book-sync pass (FYERS order book and positions only)'


def fyers_adopt(db, order, book=None, fills=None, ltp=None) -> None:
    """order_engine._adopt_position: a position the owner opened in the FYERS app became a platform row."""
    try:
        sym = _bare(order.symbol)
        record(db, user_id=order.user_id, kind='fyers_adopt', order=order, strategy='fyers', data={
            **_ticket(order), 'avg_price': order.fill_price,
            'own_stop_order': bool(order.stop_order_id), 'own_target_order': bool(order.target_order_id),
            'entry_fills': _book_rows(book, sym, set(fills or [])), 'user_orders': _book_rows(book, sym),
            'context': {'orb': None, 'smc': None, 'radar': _NO_RADAR, 'last_price': ltp,
                        'since_open_sec': _since_open()}})
    except Exception as e:
        _complain('fyers_adopt', e)


def fyers_merge(db, order, added, avg=None, held_before=None, book=None, at_close: bool = False,
                fills=None) -> None:
    """order_engine._merge_into_row / _absorb_added_at_close: shares the owner added in the FYERS app are now
    part of a platform position."""
    try:
        before_avg = None
        try:                                     # the average before this merge, from the unsaved change itself
            gone = sa_inspect(order).attrs.fill_price.history.deleted
            before_avg = gone[0] if gone else None
        except Exception:
            pass
        record(db, user_id=order.user_id, kind='fyers_merge', order=order, data={
            **_ticket(order), 'added': added, 'avg_price': avg if avg else order.fill_price,
            'avg_price_before': before_avg, 'held_before': held_before, 'at_close': bool(at_close),
            'added_fills': [{'qty': q, 'price': p} for q, p in (fills or [])],
            'user_orders': _book_rows(book, _bare(order.symbol)),
            'context': {'orb': None, 'smc': None, 'radar': _NO_RADAR, 'last_price': None,
                        'since_open_sec': _since_open()}})
    except Exception as e:
        _complain('fyers_merge', e)


# ---------------------------------------------------------------------------------------------- web hooks

def context(db, user, symbol) -> dict:
    """The context snapshot for a decision made in a web request: ONE radar read and ONE SMC read. Never raises."""
    sym = _bare(symbol)
    out = {'orb': None, 'smc': None, 'auto_verdict': None, 'last_price': None, 'since_open_sec': _since_open(),
           'orb_readable': False, 'smc_readable': False}
    offline = False
    try:
        from . import scanners
        st = scanners.radar_state(db, user) or {}
        offline = bool(st.get('offline'))
        if st.get('data_mode') == 'live' and 'all' in st:
            out['orb_readable'] = True
            out['orb'] = next((r for r in (st.get('all') or [])
                               if isinstance(r, dict) and _bare(r.get('symbol')) == sym), None)
    except Exception as e:
        _complain('context radar', e)
    if not offline:                              # an unreachable scanner is asked once, not twice
        try:
            from . import scanners
            st = scanners.smc_state(db, user) or {}
            if not st.get('offline') and 'opportunities' in st:
                out['smc_readable'] = True
                out['smc'] = next((r for r in (st.get('opportunities') or [])
                                   if isinstance(r, dict) and _bare(r.get('symbol')) == sym), None)
        except Exception as e:
            _complain('context smc', e)
    try:
        from .models import AutoVerdict
        day = _now_ist().date().isoformat()
        out['auto_verdict'] = {v.strategy: {'side': v.side, 'code': v.code, 'reason': v.reason}
                               for v in db.query(AutoVerdict).filter_by(user_id=user.id, day=day, symbol=sym).all()
                               } or None
    except Exception as e:
        _complain('context verdict', e)
    out['last_price'] = (out['orb'] or {}).get('price') or (out['smc'] or {}).get('price')
    return out


def _order_row(db, oid, user_id):
    """The order as the DATABASE has it, as plain columns - not the entity: nothing enters (or is refreshed in) the
    handler's session, so its own queries load or re-use the row exactly as they would without the log."""
    from .models import Order as O
    return (db.query(O.id, O.user_id, O.symbol, O.side, O.qty, O.entry, O.stop, O.target, O.order_type, O.status,
                     O.source, O.margin_used, O.fill_price, O.created_at, O.filled_at, O.mode, O.sim, O.note)
            .filter(O.id == oid, O.user_id == user_id).first())


def before(fn, args, kwargs):
    """Called by routers/trading.py's `_logged` wrapper BEFORE a handler runs: who, which order, and the order
    as it stood (so an edit can be recorded as old -> new). Returns None when anything is missing."""
    try:
        import inspect
        a = inspect.signature(fn).bind_partial(*args, **kwargs).arguments
        db, user, oid = a.get('db'), a.get('user'), a.get('oid')
        if not isinstance(db, Session) or user is None:
            return None
        snap = {'db': db, 'user_id': user.id, 'oid': oid, 'at': datetime.utcnow(), 't0': time.monotonic(),
                'order': None}
        if oid is not None:
            o = _order_row(db, oid, user.id)
            if o is not None:
                snap['order'] = {**_ticket(o), 'created_at': o.created_at}
        return snap
    except Exception as e:
        _complain('before', e)
        return None


def _refusal(res):
    """(refused?, message, http status) of a handler's reply."""
    code = getattr(res, 'status_code', None)
    if code is None or int(code) < 400:
        return False, None, code
    try:
        msg = json.loads(bytes(res.body).decode('utf-8')).get('error')
    except Exception:
        msg = None
    return True, msg, int(code)


def after(what: str, snap, res) -> None:
    """Called by the `_logged` wrapper AFTER the handler has finished (its order is sent and saved). On the request
    it only reads the order's columns once and puts plain values on the writer's queue; the CONTEXT (scanner reads)
    is fetched by the writer thread. `what`: confirm | skip | edit | place | close | cancel."""
    if not snap:
        return
    try:
        db = snap['db']
        refused, msg, code = _refusal(res)
        oid = snap.get('oid')
        if what == 'place':
            if refused or not isinstance(res, dict) or not res.get('id'):
                return                              # nothing was placed
            oid = res['id']
        if what in ('skip', 'edit') and refused:
            return                                  # nothing changed
        o = _order_row(db, oid, snap['user_id']) if oid is not None else None
        if o is None:
            return
        was = snap.get('order') or {}
        at = snap['at']
        recs = []

        def put(kind, data, unreal=None):
            rec = _plain(_build(user_id=snap['user_id'], kind=kind, order=o, at=at, data=data))
            if unreal:
                rec['unreal'] = unreal
            recs.append(rec)

        waited = _secs(at, was.get('created_at') or o.created_at)
        if what == 'confirm':
            put('ticket_refused' if refused else 'ticket_confirmed',
                {**_ticket(o), 'secs_since_shown': waited, 'status_before': was.get('status'),
                 **({'message': msg, 'http_status': code} if refused else {})})
        elif what == 'skip':
            put('ticket_skipped', {**_ticket(o), 'secs_since_shown': waited})
        elif what == 'edit':
            now_ = _ticket(o)
            kind = 'ticket_edit' if was.get('status') == 'awaiting' else 'order_edit'
            for f in _EDIT_FIELDS:
                if f in was and was.get(f) != now_.get(f):
                    put(kind, {'field': f, 'old': was.get(f), 'new': now_.get(f), 'status': was.get('status'),
                               'secs_since_shown': waited, **{k: now_.get(k) for k in ('side', 'qty', 'entry', 'stop',
                                                                                      'target', 'order_type',
                                                                                      'fill_price', 'risk_inr')}})
        elif what == 'place':
            t = _ticket(o)
            put('manual_order', {**t, 'form': {'symbol': o.symbol, 'note': o.note,
                                               **{k: t.get(k) for k in ('side', 'qty', 'entry', 'stop', 'target',
                                                                        'order_type', 'source')}}})
        elif what in ('close', 'cancel'):
            basis = o.fill_price if o.fill_price is not None else o.entry
            unreal = ((float(basis), int(o.qty), 1 if o.side == 'LONG' else -1)
                      if (what == 'close' and basis and o.qty) else None)
            put('order_close' if what == 'close' else 'order_cancel',
                {**_ticket(o), 'ok': not refused, 'status_before': was.get('status'),
                 'held_sec': _secs(at, o.filled_at), **({'message': msg, 'http_status': code} if refused else {})},
                unreal)
        _submit(db.get_bind(), recs, ctx={'user_id': snap['user_id'], 'symbol': o.symbol, 't0': snap['t0']})
    except Exception as e:
        _complain(f'after {what}', e)


# ---------------------------------------------------------------------------------------------- reading

def public(row) -> dict:
    """One log row as the export returns it."""
    return {'id': row.id, 'at': row.at.isoformat() if row.at else None, 'day': row.day, 'user_id': row.user_id,
            'order_id': row.order_id, 'symbol': row.symbol, 'strategy': row.strategy, 'kind': row.kind,
            'mode': row.mode, 'sim': row.sim or 0, 'data': row.data or {}}


def _t(v):
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None


def _gap(later, earlier):
    a, b = _t(later), _t(earlier)
    return round((a - b).total_seconds(), 1) if (a and b) else None


_DECIDED = {'ticket_confirmed': 'confirmed', 'ticket_skipped': 'skipped', 'ticket_withdrawn': 'withdrawn'}


def join_day(rows: list) -> dict:
    """PURE: join log rows (dicts as the export returns them, any order, one day or several) into

      tickets   - one per order the engine prepared: shown -> edits -> decided -> fill -> exit, with the delays
                  (decide_secs, fill_secs after the decision, hold_secs) and the context at the decision;
      positions - one per order that became a position (a filled ticket, a manual order, a FYERS adoption):
                  how it was opened, merges and edits while held, the close request, the exit and its P&L.

    A stage that is not in the rows is None - nothing is invented. Rows without an order_id are counted in
    `unattached`."""
    by: dict = {}
    unattached = 0
    for r in sorted(rows or [], key=lambda r: (str(r.get('at') or ''), r.get('id') or 0)):
        if r.get('order_id') is None:
            unattached += 1
            continue
        by.setdefault(r['order_id'], []).append(r)
    tickets, positions = [], []
    for oid, rs in by.items():
        def first(*kinds):
            return next((r for r in rs if r.get('kind') in kinds), None)

        def every(*kinds):
            return [r for r in rs if r.get('kind') in kinds]

        def d(r):
            return (r or {}).get('data') or {}

        head = rs[0]
        base = {'order_id': oid, 'symbol': head.get('symbol'), 'strategy': head.get('strategy'),
                'mode': head.get('mode'), 'sim': head.get('sim') or 0, 'day': head.get('day')}
        shown, fill, exit_ = first('ticket_shown'), first('fill'), first('exit')
        edits = [{'at': e.get('at'), 'kind': e.get('kind'), 'field': d(e).get('field'), 'old': d(e).get('old'),
                  'new': d(e).get('new'), 'price': d(e).get('price')}
                 for e in every('ticket_edit', 'order_edit')]
        if shown is not None or first('ticket_confirmed', 'ticket_skipped', 'ticket_withdrawn', 'ticket_refused'):
            dec = first('ticket_confirmed', 'ticket_skipped', 'ticket_withdrawn')
            auto = d(shown).get('exec_mode') == 'auto' and d(shown).get('status') != 'awaiting'
            decision = _DECIDED[dec['kind']] if dec else ('auto' if auto else 'undecided')
            decided_at = dec.get('at') if dec else (shown.get('at') if (auto and shown) else None)
            decide_secs = None
            if dec:
                decide_secs = _gap(dec.get('at'), shown.get('at')) if shown else None
                if decide_secs is None:
                    decide_secs = d(dec).get('secs_since_shown')
            tickets.append({
                **base, 'side': d(shown).get('side') or d(dec).get('side'),
                'exec_mode': d(shown).get('exec_mode'), 'shown_at': shown.get('at') if shown else None,
                'shown': {k: d(shown).get(k) for k in ('qty', 'entry', 'stop', 'target', 'order_type', 'risk_inr')}
                if shown else None,
                'signal': d(shown).get('signal'),
                'edits': [e for e in edits if e['kind'] == 'ticket_edit'],
                'refusals': [{'at': r.get('at'), 'message': d(r).get('message')} for r in every('ticket_refused')],
                'decision': decision, 'decided_at': decided_at, 'decide_secs': decide_secs,
                'reason': d(dec).get('reason') if dec and dec['kind'] == 'ticket_withdrawn' else None,
                'decided': {k: d(dec).get(k) for k in ('qty', 'entry', 'stop', 'target', 'order_type', 'risk_inr',
                                                       'price')} if dec else None,
                'context': d(dec).get('context') if dec else None,
                'fill_at': fill.get('at') if fill else None, 'fill_price': d(fill).get('price'),
                'fill_secs': _gap(fill.get('at'), decided_at) if (fill and decided_at) else None,
                'exit_at': exit_.get('at') if exit_ else None, 'exit_price': d(exit_).get('price'),
                'exit_reason': d(exit_).get('reason'), 'pnl': d(exit_).get('pnl'),
                'hold_secs': _gap(exit_.get('at'), fill.get('at')) if (exit_ and fill) else None,
            })
        adopt, manual = first('fyers_adopt'), first('manual_order')
        opened = fill or adopt
        if opened is not None:
            via = 'fyers' if adopt else 'manual' if manual else 'ticket' if shown else 'unknown'
            close_req = next((r for r in every('order_close') if d(r).get('ok')), None)
            positions.append({
                **base, 'opened_via': via, 'opened_at': opened.get('at'),
                'side': d(opened).get('side'),
                'entry_price': d(opened).get('price') if opened is fill else d(opened).get('avg_price'),
                'qty': d(opened).get('qty'),
                'context_at_open': d(adopt or manual).get('context') if (adopt or manual) else None,
                'merges': [{'at': m.get('at'), 'added': d(m).get('added'), 'avg_price': d(m).get('avg_price'),
                            'at_close': d(m).get('at_close')} for m in every('fyers_merge')],
                'edits': [e for e in edits if e['kind'] == 'order_edit'],
                'close_requested_at': close_req.get('at') if close_req else None,
                'close_context': d(close_req).get('context') if close_req else None,
                'exit_at': exit_.get('at') if exit_ else None, 'exit_price': d(exit_).get('price'),
                'exit_qty': d(exit_).get('qty'), 'exit_reason': d(exit_).get('reason'),
                'pnl': d(exit_).get('pnl'), 'result_r': d(exit_).get('result_r'),
                'hold_secs': _gap(exit_.get('at'), opened.get('at')) if exit_ else None,
                'close_secs': _gap(exit_.get('at'), close_req.get('at')) if (exit_ and close_req) else None,
            })
    return {'tickets': tickets, 'positions': positions, 'unattached': unattached}
