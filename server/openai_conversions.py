"""OpenAI Ads Conversions API: forward a few product milestones (sign-up, broker connected, first trade...) server-side.

Docs (verified 2026-12-19): https://developers.openai.com/ads/conversions-api  and
https://developers.openai.com/ads/supported-events
  * POST https://bzr.openai.com/v1/events?pid=<PIXEL_ID>, header `Authorization: Bearer <CONVERSIONS API KEY>`, JSON body
    {"validate_only": bool, "events": [...]}. At most 1,000 events per request; one bad event fails the whole batch.
  * Each event: id (reused on retries -> OpenAI dedups on pixel id + event name + id, first one wins), type,
    timestamp_ms (within the last 7 days), action_source "web" + source_url, optional user {emails_sha256,
    external_ids_sha256, ...} (SHA-256 hex of the NORMALIZED value: email = trimmed + lowercased), data {type: ...}.
  * "validate_only": true validates without saving (test mode).

OFF unless BOTH env vars are set: OPENAI_CONVERSIONS_API_KEY and OPENAI_PIXEL_ID (the Helm chart wires them from the
cluster secret only when `openaiConversions.enabled`). Other env:
  OPENAI_CONVERSIONS_VALIDATE_ONLY=1  send every event with validate_only=true (nothing is stored by OpenAI)
  OPENAI_CONVERSIONS_ENDPOINT         override the endpoint (tests point it at a local fake server)

Guarantees:
  * never blocks a request: track() only puts on a bounded in-memory queue (full -> the event is dropped and counted);
    one daemon worker thread does all network I/O;
  * never raises into the caller and never crashes the worker;
  * retries 429 / 5xx / network errors with exponential backoff (honours Retry-After), keeps the same event id;
    a 400 on a batch is retried event by event so one bad event cannot sink the others; a 401/403 (bad key or pixel
    id) is logged once and pauses sending for an hour (health() / /readyz show it); other 4xx are dropped;
  * dedup: a stable id per milestone (`<event>-<pseudonym>[-YYYYMMDD]`, see event_id) plus a bounded
    in-process "already sent" set, so a retry or a second pod never double-counts.

PRIVACY - what is sent, and nothing else: the event name, its time, the page it belongs to (source_url, a fixed app
path), the SHA-256 of the user's normalized email and a pseudonymous id (HMAC of the user id with SESSION_SECRET, then
SHA-256; the event id carries the same pseudonym, never the raw user id). Never: names, IP address,
user agent, prices, quantities, P&L, capital, tokens, broker or app ids, symbols. The public FAQ says so
(web/src/faq.json + web/index.html + web/public/llms-full.txt) - change them together.

Check it end to end without storing anything (inside a pod):  python -m server.openai_conversions check
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import queue
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

log = logging.getLogger('openai_conversions')

DEFAULT_ENDPOINT = 'https://bzr.openai.com/v1/events'
QUEUE_MAX = 1000            # pending events held in memory; beyond this new events are dropped (counted)
BATCH_MAX = 50              # events per request (the API allows 1,000)
MAX_ATTEMPTS = 6            # per request, for retryable failures
BACKOFF_BASE = 1.0          # seconds; doubles each attempt
BACKOFF_CAP = 60.0
RETRY_AFTER_CAP = 300.0
TIMEOUT = 10.0
MAX_AGE_MS = 7 * 24 * 3600 * 1000 - 10 * 60 * 1000   # the API rejects events older than 7 days (10 min margin)
SEEN_MAX = 20000

# Our milestone -> (OpenAI event type, custom_event_name or None, app path used as source_url).
EVENTS = {
    'signup':             ('registration_completed', None, '/'),
    'broker_connected':   ('custom', 'broker_connected', '/brokers'),
    'broker_daily_login': ('custom', 'broker_daily_login', '/brokers'),
    'first_paper_trade':  ('custom', 'first_paper_trade', '/trades'),
    'first_live_trade':   ('custom', 'first_live_trade', '/trades'),
}
_DATA_TYPE = {'registration_completed': 'customer_action', 'custom': 'custom'}

_lock = threading.Lock()
_q: 'queue.Queue[dict]' = queue.Queue(maxsize=QUEUE_MAX)
_worker: threading.Thread | None = None
_seen: 'OrderedDict[str, None]' = OrderedDict()
stats = {'queued': 0, 'sent': 0, 'dropped_full': 0, 'dropped_rejected': 0, 'dropped_retries': 0,
         'dropped_stale': 0, 'dropped_auth': 0, 'duplicates': 0}
KNOWN_MAX = 200_000         # (user, mode) pairs known to have an opened trade (in-process cache, cleared if it grows)
# (user, mode) -> _DONE once the milestone was reported, or the id of the user's first opened row when that row is
# someone else's (opened before / in another process). A later note of exactly that id from THIS process means the
# row was ours after all (its after_commit ran after the check) -> checked again.
_known_opened: dict = {}
_DONE = -1
_noted: dict = {}           # (user, mode) -> ids of opened rows noted by this process, until the check settles it
_check_queued: set = set()
AUTH_PAUSE = 3600.0         # after a 401/403 (bad key / pixel id): send nothing for an hour, log once
_auth_paused_until = 0.0


# ---------------------------------------------------------------------------------------------- config
def _env(name: str) -> str:
    return (os.environ.get(name) or '').strip()


def enabled() -> bool:
    return bool(_env('OPENAI_CONVERSIONS_API_KEY') and _env('OPENAI_PIXEL_ID'))


def validate_only() -> bool:
    return _env('OPENAI_CONVERSIONS_VALIDATE_ONLY').lower() in ('1', 'true', 'yes')


def _endpoint() -> str:
    url = _env('OPENAI_CONVERSIONS_ENDPOINT') or DEFAULT_ENDPOINT
    p = urlsplit(url)
    # The API key goes in a header: only ever to https, or plain http on the local machine (tests).
    if p.scheme == 'https' or (p.scheme == 'http' and p.hostname in ('127.0.0.1', 'localhost', '::1')):
        return url
    return DEFAULT_ENDPOINT


def _base_url() -> str:
    return (_env('PUBLIC_BASE_URL') or 'https://intraday.live').rstrip('/')


# ---------------------------------------------------------------------------------------------- hashing
def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def hash_email(email: str) -> str | None:
    """Per the docs: trim surrounding whitespace, lowercase, SHA-256 of the UTF-8 bytes, lowercase hex."""
    e = (email or '').strip().lower()
    return _sha256(e) if e and '@' in e else None


def _pseudonym(user_id) -> str | None:
    """HMAC-SHA256 of the numeric user id keyed with this deployment's SESSION_SECRET: stable while that secret is, and
    not reversible by hashing small integers. None without a secret."""
    secret = _env('SESSION_SECRET')
    s = str(user_id).strip() if user_id is not None else ''
    if not (secret and s):
        return None
    return hmac.new(secret.encode('utf-8') + b'|openai-conversions', s.encode('utf-8'), hashlib.sha256).hexdigest()


def hash_external_id(user_id) -> str | None:
    """`external_ids_sha256`: SHA-256 of the pseudonymous id (the docs ask for a hash of a stable, pseudonymous
    customer identifier). No secret -> no external id is sent at all."""
    p = _pseudonym(user_id)
    return _sha256(p) if p else None


def event_id(kind: str, user_id, dedup_key: str | None = None) -> str:
    """Stable per milestone (OpenAI dedups on it). Carries the pseudonym, never the raw user id - and never an
    unkeyed hash of it (reversible by hashing small integers): without SESSION_SECRET there is no id (ValueError),
    and `track` sends nothing."""
    p = _pseudonym(user_id)
    if not p:
        raise ValueError('no SESSION_SECRET: no pseudonymous event id')
    who = p[:24]
    return f'{kind}-{who}' + (f'-{dedup_key}' if dedup_key else '')


# ---------------------------------------------------------------------------------------------- events
def build_event(kind: str, user_id, email: str | None, *, dedup_key: str | None = None,
                ts_ms: int | None = None) -> dict:
    etype, custom, path = EVENTS[kind]
    ev = {
        'id': event_id(kind, user_id, dedup_key),
        'type': etype,
        'timestamp_ms': int(ts_ms if ts_ms is not None else time.time() * 1000),
        'action_source': 'web',
        'source_url': _base_url() + path,
        'data': {'type': _DATA_TYPE[etype]},
    }
    if custom:
        ev['custom_event_name'] = custom
    user = {}
    h = hash_email(email or '')
    if h:
        user['emails_sha256'] = [h]
    x = hash_external_id(user_id)
    if x:
        user['external_ids_sha256'] = [x]
    if user:
        ev['user'] = user
    return ev


_no_secret_warned = False


def _warn_no_secret() -> None:
    """SESSION_SECRET is missing: events are not sent (the pseudonymous ids need it). Logged once per process."""
    global _no_secret_warned
    if not _no_secret_warned:
        _no_secret_warned = True
        log.warning('openai conversions: SESSION_SECRET is not set - no events are sent (ids must be keyed)')


def track(kind: str, user_id, email: str | None = None, *, dedup_key: str | None = None) -> bool:
    """Queue one milestone for OpenAI. Returns True when queued. Never raises, never blocks; a no-op when OFF."""
    try:
        if not enabled() or kind not in EVENTS or user_id is None:
            return False
        if not _env('SESSION_SECRET'):
            _warn_no_secret()
            return False
        if (email or '').strip().lower().endswith('@local.test'):     # the DEV_LOGIN user is never a conversion
            return False
        ev = build_event(kind, user_id, email, dedup_key=dedup_key)
        with _lock:
            if ev['id'] in _seen:
                stats['duplicates'] += 1
                return False
            _seen[ev['id']] = None
            while len(_seen) > SEEN_MAX:
                _seen.popitem(last=False)
        try:
            _q.put_nowait(ev)
        except queue.Full:
            with _lock:
                stats['dropped_full'] += 1
                _seen.pop(ev['id'], None)
            log.warning('openai conversions: queue full, dropped %s', kind)
            return False
        with _lock:
            stats['queued'] += 1
        _ensure_worker()
        return True
    except Exception as e:                                         # pragma: no cover - belt and braces
        log.warning('openai conversions: track failed: %s', type(e).__name__)
        return False


# ---------------------------------------------------------------------------------------------- worker
def _ensure_worker() -> None:
    global _worker
    with _lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name='openai-conversions', daemon=True)
            _worker.start()


def _run() -> None:
    while True:
        try:
            first = _q.get()
            batch = [first]
            while len(batch) < BATCH_MAX:
                try:
                    batch.append(_q.get_nowait())
                except queue.Empty:
                    break
            try:
                events = []
                for item in batch:
                    if '_check' in item:
                        _process_check(item['_check'])
                    else:
                        events.append(item)
                if events:
                    _deliver(events)
            finally:
                for _ in batch:
                    _q.task_done()
        except Exception as e:                                     # the worker never dies
            log.warning('openai conversions: worker error: %s', type(e).__name__)
            time.sleep(1)


def _deliver(batch: list[dict]) -> None:
    global _auth_paused_until
    now = int(time.time() * 1000)
    fresh = [e for e in batch if now - e['timestamp_ms'] < MAX_AGE_MS]
    with _lock:
        stats['dropped_stale'] += len(batch) - len(fresh)
    if not fresh:
        return
    if time.time() < _auth_paused_until:
        with _lock:
            stats['dropped_auth'] += len(fresh)
        return
    status = _send_with_retries(fresh)
    if status == 'ok':
        with _lock:
            stats['sent'] += len(fresh)
    elif status == 'auth':
        # The key or pixel id is wrong: every request would fail the same way. One log line, then pause.
        _auth_paused_until = time.time() + AUTH_PAUSE
        with _lock:
            stats['dropped_auth'] += len(fresh)
        log.error('openai conversions: API key / pixel id rejected (401/403) - sending paused for %d min; '
                  'run `python -m server.openai_conversions check`', int(AUTH_PAUSE // 60))
    elif status == 'rejected' and len(fresh) > 1:
        for ev in fresh:                     # one invalid event fails the whole batch: find it, keep the rest
            _deliver([ev])
    elif status == 'rejected':
        with _lock:
            stats['dropped_rejected'] += 1
    else:
        with _lock:
            stats['dropped_retries'] += len(fresh)
            for ev in fresh:                 # not delivered: let the next occurrence of the milestone try again
                _seen.pop(ev['id'], None)


def health() -> dict:
    """On/off, whether OpenAI rejected the key, counters. Never the key itself. (/readyz shows only `state`.)"""
    if not enabled():
        state = 'off'
    elif time.time() < _auth_paused_until:
        state = 'auth_failed'
    else:
        state = 'ok'
    with _lock:
        counts = dict(stats)
    return {'enabled': enabled(), 'state': state, 'validate_only': validate_only(), 'queue': _q.qsize(), **counts}


def _retry_after(resp) -> float | None:
    try:
        v = resp.headers.get('retry-after')
        return min(float(v), RETRY_AFTER_CAP) if v is not None else None
    except (TypeError, ValueError):
        return None


def post_events(events: list[dict], *, force_validate: bool = False):
    """One HTTP request. Returns the httpx response (raises on network errors)."""
    import httpx
    body = {'validate_only': bool(force_validate or validate_only()), 'events': events}
    return httpx.post(_endpoint(), params={'pid': _env('OPENAI_PIXEL_ID')}, json=body, timeout=TIMEOUT,
                      headers={'Authorization': 'Bearer ' + _env('OPENAI_CONVERSIONS_API_KEY'),
                               'Content-Type': 'application/json'})


def _send_with_retries(events: list[dict]) -> str:
    """'ok' | 'auth' (401/403) | 'rejected' (another 4xx other than 429: do not retry) | 'gave_up'."""
    delay = BACKOFF_BASE
    for attempt in range(1, MAX_ATTEMPTS + 1):
        wait = None
        try:
            r = post_events(events)
            if 200 <= r.status_code < 300:
                return 'ok'
            if r.status_code in (401, 403):
                return 'auth'
            if r.status_code == 429 or r.status_code >= 500:
                wait = _retry_after(r)
                log.warning('openai conversions: HTTP %s (attempt %s/%s)', r.status_code, attempt, MAX_ATTEMPTS)
            else:
                # The body is OpenAI's validation message - it never contains our key. Trimmed for the log.
                log.warning('openai conversions: HTTP %s, %s event(s) rejected: %s', r.status_code, len(events),
                            (r.text or '')[:300].replace('\n', ' '))
                return 'rejected'
        except Exception as e:
            log.warning('openai conversions: %s (attempt %s/%s)', type(e).__name__, attempt, MAX_ATTEMPTS)
        if attempt < MAX_ATTEMPTS:
            time.sleep(wait if wait is not None else delay)
            delay = min(delay * 2, BACKOFF_CAP)
    return 'gave_up'


def flush(timeout: float = 10.0) -> bool:
    """Wait until everything queued has been delivered or dropped (tests, graceful shutdown)."""
    end = time.time() + timeout
    while time.time() < end:
        if _q.unfinished_tasks == 0:
            return True
        time.sleep(0.02)
    return False


def shutdown(timeout: float = 5.0) -> bool:
    """Graceful shutdown: give queued events up to `timeout` seconds to go out. Bounded - never holds a pod up."""
    try:
        return flush(timeout)
    except Exception:
        return False


def _reset_for_tests() -> None:
    global _auth_paused_until, _no_secret_warned
    _auth_paused_until = 0.0
    _no_secret_warned = False
    with _lock:
        _known_opened.clear()
        _noted.clear()
        _check_queued.clear()
        _seen.clear()
        for k in stats:
            stats[k] = 0


# ---------------------------------------------------------------------------------------------- order hooks
# "First paper trade" / "first live trade" = the first of the user's orders, in that mode, that actually OPENED (a fill:
# status 'open', or a row written straight as 'closed'). Not an unconfirmed semi ticket ('awaiting'), not a working
# order ('pending'), not a rejected / cancelled one, not a practice-simulation row (sim=1) and not a trade placed by hand
# in the FYERS app and adopted into the book (source 'fyers').
#   * after_flush notes every Order whose status became open/closed in that flush (new rows and status changes);
#   * after the OUTERMOST transaction commits, after_commit only records the ids in memory and puts a check on the
#     bounded queue (no database access on the committing thread - that can be the live-fill commit right before the
#     protective stop is placed). The worker thread then runs one small query on its own short-lived connection: the
#     user's opened row with the lowest id in that mode is one this process noted -> event. Rows committed at the
#     same time (here or in another pod) cannot change the answer, so exactly one process reports the milestone.
#   * (user, mode) pairs found to have an opened trade are remembered in-process, so the check runs about once per
#     user and mode per process lifetime (a restart just re-checks; the check is idempotent).
#     So several trades opened in one commit still give exactly one event, and a row rolled back with a savepoint (or
#     whose status change was rolled back) simply is not found - nothing per-transaction can go stale.
#   * Edge: an order placed earlier but filled later than the user's first opened trade has a lower id. In-process the
#     (user, mode) is already known, so nothing happens; after a restart it could be reported again - with the SAME
#     event id, which OpenAI dedups (first one wins).
#   * notes are dropped when the outermost transaction ends (commit or rollback); a savepoint rollback keeps the notes
#     of the enclosing transaction.
# Runs only while the feature is ON.
_OPENED = ('open', 'closed')
_NOTES = '_oai_opened'


def _mode(v) -> str:
    return 'live' if (v or 'paper') == 'live' else 'paper'


def _after_flush(session, _ctx) -> None:
    try:
        if not enabled() or os.environ.get('RADAR_DEMO') == '1':
            return
        from sqlalchemy import inspect as sa_inspect

        from .models import Order
        new = set(session.new)
        for obj in list(new) + list(session.dirty):
            if not isinstance(obj, Order) or getattr(obj, 'sim', 0) or (obj.source or '') == 'fyers':
                continue
            if obj.status not in _OPENED or obj.id is None or obj.user_id is None:
                continue
            if obj not in new:
                # An existing row counts only when it becomes 'open' (a fill). Becoming 'closed' means it was open
                # already (lifecycle pending -> open -> closed); the old value is often not loaded after a commit.
                hist = sa_inspect(obj).attrs.status.history
                if obj.status != 'open' or not hist.added or any(v in _OPENED for v in (hist.deleted or ())):
                    continue
            session.info.setdefault(_NOTES, set()).add((obj.user_id, _mode(obj.mode), obj.id))
    except Exception as e:
        log.warning('openai conversions: order note skipped: %s', type(e).__name__)


def _after_commit(session) -> None:
    """On the COMMITTING thread (e.g. the live-fill commit just before the protective stop is placed): no database
    access, no pool checkout, no I/O - only in-memory bookkeeping and a non-blocking put on the bounded queue."""
    try:
        notes = session.info.pop(_NOTES, None)
        if not notes or not enabled():
            return
        bind = session.get_bind()
        for uid, mode, oid in notes:
            key = (uid, mode)
            with _lock:
                known = _known_opened.get(key)
                if known is not None and known != oid:
                    continue                                        # has an opened trade already: never first again
                _noted.setdefault(key, set()).add(oid)
                if key in _check_queued:
                    continue                                        # a check for this user/mode is already waiting
                _check_queued.add(key)
            try:
                _q.put_nowait({'_check': (bind, uid, mode)})
            except queue.Full:
                with _lock:
                    _check_queued.discard(key)
                    stats['dropped_full'] += 1
                continue
            _ensure_worker()
    except Exception as e:
        log.warning('openai conversions: first-trade note skipped: %s', type(e).__name__)


def _process_check(job) -> None:
    """On the worker thread. The user's first trade is their opened row with the LOWEST id in that mode (ids only
    grow); it is reported when THIS process noted that row. Race-proof:
      * the verdict compares the query's answer with the notes as they are AFTER the query (a lower-id row noted while
        the query ran counts);
      * a lower-id row whose note arrives after the verdict is remembered by id (see _known_opened) and re-checked;
      * only the ids actually evaluated are dropped from the notes."""
    bind, uid, mode = job
    key = (uid, mode)
    with _lock:
        _check_queued.discard(key)
        if _known_opened.get(key) == _DONE:
            _noted.pop(key, None)
            return
        evaluated = set(_noted.get(key, ()))
    if not evaluated:
        return
    try:
        first_id = _first_trade_check(bind, uid, mode)
    except Exception as e:                                          # DB trouble: try again on the next opened trade
        log.warning('openai conversions: first-trade check failed: %s', type(e).__name__)
        return
    if first_id is None:
        return                                                      # rolled back (savepoint) or no longer open
    with _lock:
        if _known_opened.get(key) == _DONE:
            return
        ours = first_id in evaluated or first_id in _noted.get(key, ())
        if len(_known_opened) >= KNOWN_MAX:
            _known_opened.clear()                                   # only an optimisation: the check is idempotent
        if ours:
            _known_opened[key] = _DONE
            _noted.pop(key, None)
        else:
            _known_opened[key] = first_id                           # someone else's row - unless it gets noted here
            left = _noted.get(key, set()) - evaluated
            if left:
                _noted[key] = left
            else:
                _noted.pop(key, None)
    if ours:
        try:
            email = _user_email(bind, uid)
        except Exception:
            email = None
        track(f'first_{mode}_trade', uid, email)


def _first_trade_check(bind, uid, mode):
    """The id of the user's first opened trade in this mode (lowest id), or None. Worker thread only, on its own
    short-lived connection."""
    from sqlalchemy import and_, func, or_, select

    from .models import Order
    t = Order.__table__
    in_mode = (t.c.mode == 'live') if mode == 'live' else or_(t.c.mode != 'live', t.c.mode.is_(None))
    base = and_(t.c.user_id == uid, in_mode, t.c.status.in_(_OPENED), or_(t.c.sim == 0, t.c.sim.is_(None)),
                or_(t.c.source != 'fyers', t.c.source.is_(None)))
    with bind.connect() as c:
        return c.execute(select(func.min(t.c.id)).where(base)).scalar()


def _user_email(bind, uid):
    from sqlalchemy import select

    from .models import User
    with bind.connect() as c:
        return c.execute(select(User.__table__.c.email).where(User.__table__.c.id == uid)).scalar()


def _after_transaction_end(session, transaction) -> None:
    try:
        if transaction.parent is None:          # the outermost transaction ended: commit (already consumed) or rollback
            session.info.pop(_NOTES, None)
    except Exception:
        pass


_hooks_installed = False


def install_order_hooks() -> None:
    """Idempotent. Called from server.main at import (every pod runs server.main)."""
    global _hooks_installed
    if _hooks_installed:
        return
    from sqlalchemy import event
    from sqlalchemy.orm import Session
    event.listen(Session, 'after_flush', _after_flush)
    event.listen(Session, 'after_commit', _after_commit)
    event.listen(Session, 'after_transaction_end', _after_transaction_end)
    _hooks_installed = True


# ---------------------------------------------------------------------------------------------- CLI
def _check() -> int:
    """Send ONE sample event with validate_only=true (OpenAI validates it and stores nothing). Prints only the status."""
    if not enabled():
        print('OFF: OPENAI_CONVERSIONS_API_KEY and/or OPENAI_PIXEL_ID are not set in this environment.')
        return 2
    if not _env('SESSION_SECRET'):
        print('OFF: SESSION_SECRET is not set in this environment, so no event can carry a pseudonymous id.')
        return 2
    ev = build_event('signup', 'validation-check', 'validation-check@example.com')
    try:
        r = post_events([ev], force_validate=True)
    except Exception as e:
        print(f'FAILED: could not reach {urlsplit(_endpoint()).netloc}: {type(e).__name__}')
        return 1
    print(f'HTTP {r.status_code} from {urlsplit(_endpoint()).netloc} (validate_only=true, nothing stored)')
    if not 200 <= r.status_code < 300:
        print((r.text or '')[:500])
        return 1
    print('OK: key, pixel id and event format accepted.')
    return 0


if __name__ == '__main__':   # pragma: no cover
    import sys
    if sys.argv[1:] == ['check']:
        sys.exit(_check())
    print('usage: python -m server.openai_conversions check')
    sys.exit(2)
