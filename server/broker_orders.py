"""Live order placement on the user's own broker (FYERS). Paper mode never reaches this module.

Safeguards live in the caller (server/routers/trading.py): own-broker required, risk-limit enforced,
user opt-in to live mode, and per-order confirmation. This module just translates a confirmed ticket
into a FYERS order and reports the result.

RESILIENCE (free/Standard plan: Transaction+UserInfo = 10/sec, 200/min, 1,00,000/day; exceeding the
per-minute cap >3x in a day BLOCKS the account for the rest of the day). Every broker call routes
through `_call`, which, PER broker app (FYERS quota is per app_id):
  * a rate GOVERNOR paces calls under the free-plan caps (prevention — so a 429 essentially never fires),
  * a hard thread-based TIMEOUT caps each call (the SDK has no per-call timeout),
  * a CIRCUIT BREAKER trips on repeated timeouts / 5xx / 429 and fast-fails new calls during a cooldown
    (never the square-off / kill-switch — those have their own retry-next-tick path),
  * 429 / -429 / -360 responses back off (honouring X-Retry-After-Ms on the REST calls we own).
`fetch_funds` is additionally CACHED (short TTL) so the per-tick capital cap doesn't burn the quota.
"""
from __future__ import annotations

import os
import tempfile
import re
import time
import threading
from collections import deque
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FTimeout

# The FYERS SDK writes fyersApi.log into log_path (falling back to the process CWD when empty). In the
# web pod the CWD is /app, which the non-root container user cannot write, so an empty log_path raises
# PermissionError at client construction and breaks every live-order/broker call. Point it at the temp
# dir, which is always writable.
_FYERS_LOG_DIR = tempfile.gettempdir()

# Hard ceiling on any single broker call (seconds). The fyers SDK offers no per-call timeout, so we run
# each call in a worker thread and abandon it past this ceiling (the thread finishes in the background).
_CALL_TIMEOUT = float(os.getenv('FYERS_CALL_TIMEOUT', '8'))
_MAX_BACKOFF = float(os.getenv('FYERS_MAX_BACKOFF', '3'))
_FUNDS_TTL = float(os.getenv('FYERS_FUNDS_TTL', '20'))   # cache the balance this long (quota hygiene)
_EXEC = ThreadPoolExecutor(max_workers=8, thread_name_prefix='fyers')
# Market-DATA calls (chart candles) run on their OWN workers with their OWN breaker and pacer. A slow or
# failing data host - or someone leaving a chart open - must never use up the workers, or open the
# breaker, that placing, closing, cancelling and modifying ORDERS depend on.
_DATA_EXEC = ThreadPoolExecutor(max_workers=4, thread_name_prefix='fyers-data')
_DATA_PER_SEC = int(os.getenv('FYERS_DATA_PER_SEC', '3'))
_DATA_PER_MIN = int(os.getenv('FYERS_DATA_PER_MIN', '30'))


class OrderError(RuntimeError):
    pass


class RateLimited(OrderError):
    """FYERS returned 429 / -429 / -360 (rate limit). Subclasses OrderError so existing handlers catch it."""


class BrokerUnavailable(OrderError):
    """The broker call did NOT go out (circuit open, or it never left our queue) or a read timed out.
    Nothing was placed. Subclasses OrderError."""


class BrokerUncertain(OrderError):
    """An order-sending call timed out or errored AFTER it may have reached the broker. The order may or
    may not exist there. Callers must NOT resend and must NOT record it as rejected: keep the local row
    alive and reconcile it against the order book by its orderTag. Subclasses OrderError."""


# ---------------------------------------------------------------------------
# Per-app rate governor + circuit breaker. FYERS quota is per broker app (app_id), so both are keyed by
# app_id — one user's burst never throttles or trips another user.
# ---------------------------------------------------------------------------
class _Governor:
    """Token-less sliding-window pacer. Free-plan Transaction+UserInfo = 10/sec, 200/min; we hold a
    headroom margin below that so a transient burst can't tip us over (and over the per-minute cap only
    3x/day before a full-day block). Blocks the caller briefly only when it would otherwise breach."""
    PER_SEC = int(os.getenv('FYERS_GOV_PER_SEC', '8'))
    PER_MIN = int(os.getenv('FYERS_GOV_PER_MIN', '170'))

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: deque[float] = deque()

    def try_acquire(self, wait: float = 2.0) -> bool:
        """Take one slot without queueing behind the MINUTE allowance. A burst inside one second (a chart
        opening needs two calls; two people opening charts together) is smoothed by waiting up to `wait`
        seconds for the per-second window - but if the per-minute allowance is used up it returns False at
        once, so a web request never sits here for a minute."""
        deadline = time.monotonic() + wait
        while True:
            with self._lock:
                now = time.monotonic()
                while self._hits and now - self._hits[0] > 60:
                    self._hits.popleft()
                if len(self._hits) >= self.PER_MIN:
                    return False
                if sum(1 for t in self._hits if now - t < 1.0) < self.PER_SEC:
                    self._hits.append(now)
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                while self._hits and now - self._hits[0] > 60:
                    self._hits.popleft()
                in_min = len(self._hits)
                in_sec = sum(1 for t in self._hits if now - t < 1.0)
                if in_sec < self.PER_SEC and in_min < self.PER_MIN:
                    self._hits.append(now)
                    return
                if in_sec >= self.PER_SEC:
                    oldest_in_sec = next(t for t in self._hits if now - t < 1.0)
                    wait = 1.0 - (now - oldest_in_sec)
                else:
                    wait = 60.0 - (now - self._hits[0])
            time.sleep(max(0.01, min(wait, 1.0)))


# Shared cross-pod rate limiter (Valkey/Redis). The order-engine, web and scanner run as SEPARATE pods
# but share ONE FYERS quota per app_id, so an in-process governor under-counts when two pods call at once.
# When VALKEY_URL (or REDIS_URL) is set and reachable we pace against a shared counter; otherwise we fall
# back to the in-process _Governor. A Valkey outage NEVER blocks trading — it degrades to in-process.
# The Lua atomically increments the per-second + per-minute windows and, if either would exceed the cap,
# UNDOES the increment and returns the ms to wait (so we never over-count toward the daily-block trap).
_RL_LUA = """
local s = redis.call('INCR', KEYS[1])
if tonumber(s) == 1 then redis.call('PEXPIRE', KEYS[1], 1000) end
local m = redis.call('INCR', KEYS[2])
if tonumber(m) == 1 then redis.call('PEXPIRE', KEYS[2], 60000) end
if tonumber(s) > tonumber(ARGV[1]) or tonumber(m) > tonumber(ARGV[2]) then
  redis.call('DECR', KEYS[1]); redis.call('DECR', KEYS[2])
  if tonumber(s) > tonumber(ARGV[1]) then return redis.call('PTTL', KEYS[1]) end
  return redis.call('PTTL', KEYS[2])
end
return 0
"""

_VALKEY_SENTINEL = object()
_valkey = _VALKEY_SENTINEL   # lazily resolved: a client, or None when unavailable


def _valkey_client():
    """Lazily build the shared Valkey/Redis client from VALKEY_URL / REDIS_URL. Returns None (cached) when
    the env is unset or the `redis` lib isn't installed — callers then use the in-process fallback."""
    global _valkey
    if _valkey is _VALKEY_SENTINEL:
        url = os.getenv('VALKEY_URL') or os.getenv('REDIS_URL')
        if not url:
            _valkey = None
        else:
            try:
                import redis   # redis-py speaks the Valkey protocol
                _valkey = redis.from_url(url, socket_timeout=1.0, socket_connect_timeout=1.0,
                                         decode_responses=True)
            except Exception:
                _valkey = None
    return _valkey


class _ValkeyGovernor:
    """Cross-pod pacer backed by a shared Valkey counter, keyed per app_id. Falls back to an in-process
    governor on any Valkey error so a cache outage can never stall or block trading."""
    PER_SEC, PER_MIN = _Governor.PER_SEC, _Governor.PER_MIN   # per-instance limits (the data pacer lowers them)

    def __init__(self, client, app_id: str) -> None:
        self._c = client
        self._ks = 'rl:{%s}:s' % app_id   # hash-tag keeps the pair on one slot if Valkey is clustered
        self._km = 'rl:{%s}:m' % app_id
        self._fallback = _Governor()

    def try_acquire(self, wait: float = 2.0) -> bool:
        """Shared-counter version of _Governor.try_acquire: waits out a per-second burst (a short wait
        returned by the script), gives up at once when the wait is the per-minute window. The script only
        counts a call it grants."""
        deadline = time.monotonic() + wait
        while True:
            try:
                wait_ms = self._c.eval(_RL_LUA, 2, self._ks, self._km, self.PER_SEC, self.PER_MIN)
            except Exception:
                return self._fallback.try_acquire(max(0.0, deadline - time.monotonic()))
            if not wait_ms or int(wait_ms) <= 0:
                return True
            if int(wait_ms) > 1000 or time.monotonic() >= deadline:   # > 1s can only be the minute window
                return False
            time.sleep(min(int(wait_ms) / 1000.0, 0.2))

    def acquire(self) -> None:
        for _ in range(300):   # bounded wait
            try:
                wait_ms = self._c.eval(_RL_LUA, 2, self._ks, self._km,
                                       self.PER_SEC, self.PER_MIN)
            except Exception:
                return self._fallback.acquire()   # Valkey down -> never block trading
            if not wait_ms or int(wait_ms) <= 0:
                return
            time.sleep(min(int(wait_ms) / 1000.0, 1.0))


class _Breaker:
    """Per-app circuit breaker. Opens after FAIL_THRESHOLD consecutive failures (timeout/5xx/429) and
    fast-fails for COOLDOWN seconds, then half-opens (one probe). A success closes it."""
    FAIL_THRESHOLD = int(os.getenv('FYERS_BREAKER_FAILS', '4'))
    COOLDOWN = float(os.getenv('FYERS_BREAKER_COOLDOWN', '20'))

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails = 0
        self._open_until = 0.0
        self._reason = ''

    def before(self) -> None:
        with self._lock:
            if self._open_until and time.monotonic() < self._open_until:
                raise BrokerUnavailable(
                    f'broker circuit open ({self._reason}); retry in '
                    f'{round(self._open_until - time.monotonic())}s')

    def ok(self) -> None:
        with self._lock:
            self._fails = 0
            self._open_until = 0.0
            self._reason = ''

    def fail(self, reason: str) -> None:
        with self._lock:
            self._fails += 1
            self._reason = reason
            if self._fails >= self.FAIL_THRESHOLD:
                self._open_until = time.monotonic() + self.COOLDOWN

    def state(self) -> dict:
        with self._lock:
            now = time.monotonic()
            if self._open_until and now < self._open_until:
                return {'state': 'open', 'reason': self._reason,
                        'retry_in': round(self._open_until - now)}
            return {'state': 'closed' if self._fails == 0 else 'degraded', 'fails': self._fails}


_GOVS: dict[str, _Governor] = {}
_BREAKERS: dict[str, _Breaker] = {}
_REG_LOCK = threading.Lock()


def _gov(app_id: str):
    with _REG_LOCK:
        g = _GOVS.get(app_id)
        if g is None:
            client = _valkey_client()
            g = _GOVS[app_id] = _ValkeyGovernor(client, app_id) if client is not None else _Governor()
            if app_id.endswith(':data'):
                # Chart traffic gets a SMALL allowance of its own. FYERS may count every call of an app
                # against one limit, so data + orders together must stay under it: 170 + 30 per minute is
                # still inside the 200 cap, and going over that more than a few times blocks the app for the day.
                for pacer in (g, getattr(g, '_fallback', None)):     # the Valkey pacer and its in-process fallback
                    if pacer is not None:
                        pacer.PER_SEC, pacer.PER_MIN = _DATA_PER_SEC, _DATA_PER_MIN
        return g


def _breaker(app_id: str) -> _Breaker:
    with _REG_LOCK:
        b = _BREAKERS.get(app_id)
        if b is None:
            b = _BREAKERS[app_id] = _Breaker()
        return b


def broker_health(app_id: str) -> dict:
    """Circuit state for a broker app, for the UI (#12): closed / degraded / open (+retry_in)."""
    return _breaker(app_id).state()


def _backoff(attempt: int) -> float:
    return min(_MAX_BACKOFF, 0.5 * (2 ** (attempt - 1)))


def _rate_limited(resp) -> bool:
    """True when a parsed SDK response signals a rate limit (we can't see headers through the SDK)."""
    if not isinstance(resp, dict):
        return False
    if resp.get('code') in (-429, -360, 429):
        return False if resp.get('s') == 'ok' else True
    msg = str(resp.get('message') or '').lower()
    return resp.get('s') != 'ok' and ('too many request' in msg or 'rate limit' in msg or '429' in msg)


def _call(label: str, app_id: str, fn, *, retries: int = 2, sends_order: bool = False,
          protective: bool = False, data: bool = False, block: bool = False):
    """Route one broker SDK call through the per-app governor + timeout + breaker + 429 backoff.
    Returns the parsed response (the caller still checks `s == 'ok'`).

    sends_order=True marks a call that creates an order (entry, exit leg, square-off). Those are NEVER
    resent after a timeout or a transport error: the first request is not cancelled when we stop waiting,
    so a resend can place the same order two or three times. Instead they raise BrokerUncertain and the
    caller reconciles by orderTag. A broker 429 is a definite "not placed", so that alone is retried.

    protective=True marks calls that protect an existing position (order book / positions reads, exit
    legs, cancels, modifies, square-off). They bypass the open-circuit fast-fail: a breaker tripped by
    low-priority traffic must never stop a stop order or an exit from going out.

    Raises BrokerUnavailable (nothing sent), BrokerUncertain (may have been sent), RateLimited, or
    OrderError."""
    key = f'{app_id}:data' if data else app_id     # data=True: separate breaker, pacer and workers
    br = _breaker(key)
    if not protective:
        br.before()
    attempt = 0
    while True:
        if data:
            # A chart can wait for its next refresh; a web request must not sit in a pacer queue. No room in
            # the data allowance -> say so at once (the caller keeps showing the candles it already has).
            if block:
                _gov(key).acquire()            # a background job may queue for the data allowance
            elif not _gov(key).try_acquire():
                raise RateLimited(f'{label}: chart data allowance used for this minute; retrying shortly')
        else:
            _gov(key).acquire()
        fut = (_DATA_EXEC if data else _EXEC).submit(fn)
        try:
            resp = fut.result(timeout=_CALL_TIMEOUT)
        except _FTimeout:
            br.fail('timeout')
            if fut.cancel():
                # Still queued behind hung workers: it never ran, and now never will.
                raise BrokerUnavailable(f'{label}: not sent (broker workers busy for {_CALL_TIMEOUT:g}s)')
            if sends_order:
                raise BrokerUncertain(f'{label}: no reply in {_CALL_TIMEOUT:g}s; order may exist at broker')
            if attempt < retries:
                attempt += 1
                time.sleep(_backoff(attempt))
                continue
            raise BrokerUnavailable(f'{label}: timed out after {_CALL_TIMEOUT:g}s')
        except Exception as e:   # network / SDK error
            # The SDK may RAISE on a 429 rather than return a dict. A 429 means the request was refused,
            # so it is safe to back off and retry even for an order.
            m = str(e).lower()
            if '429' in m or 'too many request' in m or 'rate limit' in m:
                br.fail('429')
                if attempt < retries:
                    attempt += 1
                    time.sleep(_backoff(attempt))
                    continue
                raise RateLimited(f'{label}: rate-limited by broker (429)') from e
            br.fail(type(e).__name__)
            if sends_order:
                raise BrokerUncertain(f'{label}: {type(e).__name__}: {e}'[:160]) from e
            raise OrderError(f'{label}: {type(e).__name__}: {e}'[:160]) from e
        if _rate_limited(resp):
            br.fail('429')
            if attempt < retries:
                attempt += 1
                time.sleep(_backoff(attempt))
                continue
            raise RateLimited(f'{label}: rate-limited by broker (429)')
        br.ok()
        return resp


def _model(app_id: str, access_token: str):
    from fyers_apiv3 import fyersModel
    # The SDK builds the Authorization header itself as "<client_id>:<token>", so it must be given the
    # BARE access token. Passing "app_id:token" here produced "app_id:app_id:token" and FYERS answered
    # every SDK call (order book, positions, place, cancel, modify) with -16 "Could not authenticate".
    # (The order WEBSOCKET is the opposite: it wants "app_id:token".)
    return fyersModel.FyersModel(client_id=app_id, token=access_token,
                                 is_async=False, log_path=_FYERS_LOG_DIR)


# FYERS order status codes (orderbook + order websocket): 1 cancelled, 2 filled, 4/6 pending,
# 5 rejected, 7 expired.
_FY_STATUS = {1: 'cancelled', 2: 'filled', 4: 'pending', 5: 'rejected', 6: 'pending', 7: 'cancelled'}


# Per-symbol tick size from the FYERS symbol master (NSE_CM.csv: column 4 = tick size, column 9 = symbol).
# NSE equity ticks are NOT uniform: the master lists 0.01, 0.05, 0.10, 0.50, 1.00 and 5.00. FYERS rejects
# any price that is not a multiple of the symbol's own tick, so a fixed 0.05 fails on e.g. a 0.10 stock.
_TICK_FALLBACK = 0.05
_TICK_LOCK = threading.Lock()
_TICK_MAP: dict[str, float] = {}
_TICK_MTIME: float | None = None


_TICK_MASTER_URL = 'https://public.fyers.in/sym_details/NSE_CM.csv'


def _tick_master_paths() -> list:
    """Where the symbol master may be cached, in order of preference. The app's data directory is read-only
    in some pods (the web pod), so the temp directory is the fallback."""
    from pathlib import Path
    from radar.utils import ROOT
    return [ROOT / 'data' / 'nse_symbols.csv', Path(tempfile.gettempdir()) / 'nse_symbols.csv']


def _tick_master_path():
    """The newest readable cached copy (or the preferred path when none exists yet)."""
    have = [p for p in _tick_master_paths() if p.exists()]
    return max(have, key=lambda p: p.stat().st_mtime) if have else _tick_master_paths()[0]


def _parse_tick_map(lines) -> dict:
    out: dict[str, float] = {}
    for line in lines:
        c = line.split(',')
        if len(c) > 9 and c[9].startswith('NSE:'):
            try:
                t = float(c[4])
            except ValueError:
                continue
            if t > 0:
                out[c[9].strip()] = t
    return out


def _load_tick_map() -> None:
    """(Re)read the cached symbol master if the file changed. Never downloads; see refresh_tick_sizes."""
    global _TICK_MTIME
    path = _tick_master_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return
    if mtime == _TICK_MTIME and _TICK_MAP:
        return
    try:
        with path.open(encoding='utf-8', errors='ignore') as f:
            out = _parse_tick_map(f)
    except OSError:
        return
    if out:
        with _TICK_LOCK:
            _TICK_MAP.clear(); _TICK_MAP.update(out)
            _TICK_MTIME = mtime


def refresh_tick_sizes() -> int:
    """Make sure today's symbol master is loaded: use a cached copy from today if there is one, else download
    it. The downloaded text is loaded into memory FIRST and only then cached to whichever location is
    writable, so a read-only disk can never leave the process without tick sizes. Returns symbols loaded."""
    import urllib.request
    from datetime import date
    from radar.utils import now_ist
    today = now_ist().date()
    fresh = [p for p in _tick_master_paths() if p.exists() and date.fromtimestamp(p.stat().st_mtime) == today]
    if fresh:
        _load_tick_map()
        if _TICK_MAP:
            return len(_TICK_MAP)
    try:
        req = urllib.request.Request(_TICK_MASTER_URL, headers={'User-Agent': 'rockstar-radar/1.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            text = resp.read().decode('utf-8', errors='ignore')
        out = _parse_tick_map(text.splitlines())
        if out:
            with _TICK_LOCK:
                _TICK_MAP.clear(); _TICK_MAP.update(out)
            for path in _tick_master_paths():
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding='utf-8')
                    globals()['_TICK_MTIME'] = path.stat().st_mtime
                    break
                except OSError:
                    continue
    except Exception as e:
        print(f'[broker] symbol master download failed (using any cached tick sizes): {e}')
        _load_tick_map()
    if not _TICK_MAP:
        print('[broker] WARNING: no tick sizes loaded (symbol master missing). LIVE ENTRIES ARE PAUSED until it loads.')
    return len(_TICK_MAP)


def tick_sizes_loaded() -> bool:
    """True once the symbol master has been read (from disk, or after refresh_tick_sizes)."""
    _ensure_tick_sizes()
    return bool(_TICK_MAP)


_TICK_TRIED_DAY = None


def _ensure_tick_sizes() -> None:
    """Load tick sizes on first use each day in ANY process. The order engine refreshes them itself, but the
    web pod also rounds prices (by-hand orders, edits to a stop or target) and never runs that loop."""
    global _TICK_TRIED_DAY
    if _TICK_MAP:
        return
    _load_tick_map()
    if _TICK_MAP:
        return
    from radar.utils import now_ist
    today = now_ist().date()
    if 'PYTEST_CURRENT_TEST' in os.environ:
        return                          # unit tests never reach out to the network from here
    if _TICK_TRIED_DAY != today:        # at most one download attempt per day from this path
        _TICK_TRIED_DAY = today
        refresh_tick_sizes()


def tick_size(symbol: str | None) -> float:
    """Tick size for a FYERS symbol (NSE:XXX-EQ). Unknown symbol -> 0.05."""
    if not symbol:
        return _TICK_FALLBACK
    _ensure_tick_sizes()
    return _TICK_MAP.get(symbol, _TICK_FALLBACK)


def _tick(p: float, symbol: str | None = None) -> float:
    """Round a price to the symbol's own tick (FYERS rejects prices that are not a tick multiple)."""
    from decimal import Decimal, ROUND_HALF_UP
    t = Decimal(str(tick_size(symbol)))
    # Decimal, not float: 1234.55 / 0.1 is 12345.499999 in binary and would round the wrong way.
    steps = (Decimal(str(round(float(p), 4))) / t).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    return float(steps * t)


def app_kind(app_id: str | None) -> str | None:
    """What a FYERS App ID may do, from its type suffix: 'trading' (-200, the only type FYERS accepts orders from) or
    'data' (any other type: quotes, history, positions - never orders). None when there is no readable suffix.
    FYERS: fyers.in/api-docs/v3/getting-started/guides/troubleshooting-guide ("Only App Type 200 supports order
    placement") and .../create-an-app/individual-app."""
    m = re.search(r'-(\d+)$', (app_id or '').strip())
    return None if m is None else ('trading' if m.group(1) == '200' else 'data')


DATA_APP_ERROR = ('Your FYERS app is data-only and cannot place orders. Connect your FYERS trading app '
                  '(App ID ending in -200) on the Broker page.')


def _refuse_data_app(app_id: str) -> None:
    """Said here, before anything is sent: FYERS would reject it with a message that does not name the cause."""
    if app_kind(app_id) == 'data':
        raise OrderError(DATA_APP_ERROR)


def place_live_order(app_id: str, access_token: str, *, symbol: str, side: str, qty: int,
                     entry: float, stop: float | None, target: float | None,
                     order_type: str = 'limit', bracket: bool = True, order_tag: str | None = None) -> str:
    """Place an INTRADAY entry order on FYERS. With bracket=True it also sends FYERS SL/target OFFSETS
    (legacy, unverified on v3). With bracket=False it places a PLAIN entry and the caller manages the
    protective stop/target as separate real orders (B1 — the reliable path). Returns the broker order id."""
    _refuse_data_app(app_id)
    data = {
        'symbol': symbol,
        'qty': int(qty),
        'type': 1 if order_type == 'limit' else 2,   # 1 = limit, 2 = market
        'side': 1 if side == 'LONG' else -1,          # 1 buy, -1 sell
        'productType': 'INTRADAY',
        'limitPrice': _tick(entry, symbol) if order_type == 'limit' else 0,   # tick-aligned (FYERS rejects otherwise)
        'stopPrice': 0,
        'validity': 'DAY',
        'disclosedQty': 0,
        'offlineOrder': False,
    }
    # FYERS takes SL/target as OFFSETS from entry (bracket legs). Only sent when bracket=True; the auto
    # path uses bracket=False and places app-managed protective legs after the fill (see place_exit_leg).
    if bracket and stop:
        data['stopLoss'] = _tick(abs(float(entry) - float(stop)), symbol)
    if bracket and target:
        data['takeProfit'] = _tick(abs(float(target) - float(entry)), symbol)
    if order_tag:
        data['orderTag'] = order_tag          # B4: reconcile orphans back to the local row
    fy = _model(app_id, access_token)
    resp = _call('place_order', app_id, lambda: fy.place_order(data), sends_order=True)
    if not isinstance(resp, dict) or resp.get('s') != 'ok' or not resp.get('id'):
        raise OrderError(str((resp or {}).get('message', 'Broker rejected the order'))[:160])
    return str(resp['id'])


def place_delivery_order(app_id: str, access_token: str, *, symbol: str, side: str, qty: int,
                         order_tag: str | None = None) -> str:
    """Place a DELIVERY (FYERS productType 'CNC') MARKET order for the swing strategy (server/swing_orders.py).
    side is 'BUY' or 'SELL'. A CNC position is carried overnight: the intraday square-off never touches it,
    and selling one needs the shares in the user's demat (FYERS also needs the user's DDPI/eDIS
    authorisation for that).

    Payload fields as in place_live_order and the FYERS v3 SDK's place_order docstring (fyers_apiv3
    fyersModel.place_order: productType 'CNC' | 'INTRADAY' | 'MARGIN' | 'MTF'; type 2 = market; side 1 buy,
    -1 sell; validity 'DAY'; offlineOrder False = placed while the market is open, True = AMO).

    Same conventions as every order-creating call: sends_order=True, so a timeout or transport error raises
    BrokerUncertain and is NEVER resent (the caller finds it in the order book by `order_tag`); a 429 is
    retried; BrokerUnavailable means nothing was sent. Returns the broker order id; OrderError on rejection."""
    if side not in ('BUY', 'SELL'):
        raise OrderError(f'bad side {side!r}')
    if int(qty) < 1:
        raise OrderError('quantity must be at least 1')
    _refuse_data_app(app_id)
    data = {
        'symbol': symbol,
        'qty': int(qty),
        'type': 2,                                    # market
        'side': 1 if side == 'BUY' else -1,
        'productType': 'CNC',                         # delivery: held overnight, never squared off
        'limitPrice': 0,
        'stopPrice': 0,
        'validity': 'DAY',
        'disclosedQty': 0,
        'offlineOrder': False,
    }
    if order_tag:
        data['orderTag'] = order_tag
    fy = _model(app_id, access_token)
    resp = _call('place_delivery', app_id, lambda: fy.place_order(data), sends_order=True)
    if not isinstance(resp, dict) or resp.get('s') != 'ok' or not resp.get('id'):
        raise OrderError(str((resp or {}).get('message', 'Broker rejected the order'))[:160])
    return str(resp['id'])


def place_exit_leg(app_id: str, access_token: str, *, symbol: str, pos_side: str, qty: int,
                   kind: str, price: float, order_tag: str | None = None) -> str:
    """B1: place a real PROTECTIVE EXIT leg for an open position — the opposite side of `pos_side`.
    kind='stop'  -> SL-Market (FYERS type 3 with stopPrice): triggers a market exit when price hits the
    stop (a guaranteed stop at the broker, independent of any bracket). kind='target' -> LIMIT exit.
    Returns the broker order id; raises OrderError on rejection."""
    fy = _model(app_id, access_token)
    exit_side = -1 if pos_side == 'LONG' else 1          # SELL to exit a long, BUY to exit a short
    if kind == 'stop':
        # FYERS v3: type 3 = Stop / SL-Market (trigger at stopPrice, fills at market); type 4 is SL-Limit.
        # A guaranteed stop needs type 3. (Docs: fyers.in/api-docs/v3 order-placement.)
        data = {'symbol': symbol, 'qty': int(qty), 'type': 3, 'side': exit_side,
                'productType': 'INTRADAY', 'limitPrice': 0, 'stopPrice': _tick(price, symbol),
                'validity': 'DAY', 'disclosedQty': 0, 'offlineOrder': False}
    else:                                                 # target: plain limit exit
        data = {'symbol': symbol, 'qty': int(qty), 'type': 1, 'side': exit_side,
                'productType': 'INTRADAY', 'limitPrice': _tick(price, symbol), 'stopPrice': 0,
                'validity': 'DAY', 'disclosedQty': 0, 'offlineOrder': False}
    if order_tag:
        data['orderTag'] = order_tag   # lets a leg whose reply was lost be found again instead of re-placed
    resp = _call(f'place_{kind}_leg', app_id, lambda: fy.place_order(data), sends_order=True, protective=True)
    if not isinstance(resp, dict) or resp.get('s') != 'ok' or not resp.get('id'):
        raise OrderError(str((resp or {}).get('message', f'Broker rejected {kind} leg'))[:160])
    OWN_LEG_QTY[str(resp['id'])] = int(qty)
    return str(resp['id'])


def modify_live_order(app_id: str, access_token: str, broker_order_id: str, *, order_type: int,
                      limit_price: float | None = None, stop_price: float | None = None,
                      qty: int | None = None, symbol: str | None = None) -> None:
    """Modify a WORKING order at the broker (FYERS `modify_order`). Used to move a protective leg when the
    dynamic target re-aims, or when the user edits a stop/target. FYERS requires `id` + `type`; only
    price/trigger/qty are modifiable (prices tick-aligned). A target leg is type 1 (limitPrice); a stop
    leg is type 3 (stopPrice). Raises OrderError on rejection. User- or engine-initiated only."""
    data: dict = {'id': str(broker_order_id), 'type': int(order_type)}
    if limit_price is not None:
        data['limitPrice'] = _tick(limit_price, symbol)
    if stop_price is not None:
        data['stopPrice'] = _tick(stop_price, symbol)
    if qty is not None:
        data['qty'] = int(qty)
    fy = _model(app_id, access_token)
    resp = _call('modify_order', app_id, lambda: fy.modify_order(data=data), protective=True)
    if not isinstance(resp, dict) or resp.get('s') != 'ok':
        raise OrderError(str((resp or {}).get('message', 'Broker rejected the modify'))[:160])
    with _MODIFY_LOCK:
        _OWN_MODIFIES[str(broker_order_id)] = time.monotonic()
        if qty is not None:
            OWN_LEG_QTY[str(broker_order_id)] = int(qty)


# When WE last modified an order (broker order id -> monotonic time). A price the app itself just set can lag in
# an order book read taken earlier in the same pass; the engine must not mistake that for the user changing it in
# the FYERS app and "adopt" the old price back.
_OWN_MODIFIES: dict[str, float] = {}
_MODIFY_LOCK = threading.Lock()
OWN_LEG_QTY: dict[str, int] = {}   # broker order id -> the quantity WE last placed/modified it to
OWN_MODIFY_GRACE_SECONDS = 60.0


def modified_by_us_recently(broker_order_id) -> bool:
    with _MODIFY_LOCK:
        t = _OWN_MODIFIES.get(str(broker_order_id))
    return t is not None and time.monotonic() - t < OWN_MODIFY_GRACE_SECONDS


def fetch_trade_averages(app_id: str, access_token: str) -> dict:
    """{broker order id -> (filled qty, TRUE average fill price)} from today's trade book. The order book's
    `tradedPrice` is TRUNCATED to 2 decimals (owner's account 2026-12-16: GLENMARK 1@3124.90 + 2@3125.00 shows
    3124.96, true 3124.9667), so P&L booked from it drifts from FYERS's own figure. Trade book rows: orderNumber,
    tradedQty, tradePrice (FYERS v3 trade book). Read-only; the caller reads it only when a fill must be priced."""
    fy = _model(app_id, access_token)
    resp = _call('tradebook', app_id, fy.tradebook, protective=True, retries=0)
    if not isinstance(resp, dict) or resp.get('s') != 'ok':
        raise OrderError(str((resp or {}).get('message', 'tradebook failed'))[:160])
    acc: dict = {}
    for t in (resp.get('tradeBook') or []):
        oid = str(t.get('orderNumber') or t.get('id_fyers') or '')
        try:
            q, px = int(t.get('tradedQty') or 0), float(t.get('tradePrice') or 0)
        except (TypeError, ValueError):
            continue
        if not oid or q <= 0 or px <= 0:
            continue
        a = acc.setdefault(oid, [0, 0.0])
        a[0] += q; a[1] += q * px
    return {oid: (q, v / q) for oid, (q, v) in acc.items() if q}


def _report(label: str, app_id: str, access_token: str, method: str, data: dict | None = None):
    """One read-only REPORT call (trade history, charges, realised P&L). Background jobs only: it queues for the
    separate data allowance and uses the data breaker, so a slow report can never pause order placement."""
    fy = _model(app_id, access_token)
    fn = getattr(fy, method, None)
    if fn is None:                                      # an older SDK without this report: unavailable, not a crash
        raise OrderError(f'{label}: not supported by the installed FYERS SDK')
    resp = _call(label, app_id, (lambda: fn(data=data)) if data is not None else fn, retries=0, data=True, block=True)
    if not isinstance(resp, dict) or resp.get('s') != 'ok':
        raise OrderError(str((resp if isinstance(resp, dict) else {}).get('message', f'{label} failed'))[:160])
    return resp


def fetch_realised_report(app_id: str, access_token: str, *, from_date: str, to_date: str) -> dict:
    """FYERS's realised P&L report for closed positions in the date range (YYYY-MM-DD, inclusive):
    {'rows': [{symbol, pnl, buy_qty, buy_rate, sell_qty, sell_rate, segment}], 'gross', 'charges', 'net'}
    (the summary figures are None when FYERS sends none)."""
    resp = _report('realised_profit_history', app_id, access_token, 'realised_profit_history',
                   {'from_date': from_date, 'to_date': to_date})
    rows = []
    for r in (resp.get('data') or []):
        if not isinstance(r, dict):
            continue
        try:
            rows.append({'symbol': str(r.get('symbol_name') or r.get('symbol') or ''),
                         'pnl': round(float(r.get('realized_pnl') or 0.0), 2),
                         'buy_qty': int(float(r.get('buy_qty') or 0)), 'buy_rate': float(r.get('buy_rate') or 0.0),
                         'sell_qty': int(float(r.get('sell_qty') or 0)), 'sell_rate': float(r.get('sell_rate') or 0.0),
                         'segment': str(r.get('segment_name') or '')})
        except (TypeError, ValueError):
            continue
    sm = resp.get('summary_data') or {}

    def num(k):
        try:
            return round(float(sm[k]), 2) if sm.get(k) is not None else None
        except (TypeError, ValueError):
            return None
    return {'rows': rows, 'gross': num('gross_pnl'), 'charges': num('charges'), 'net': num('net_pnl')}


_CHARGE_KEYS = ('brokerage', 'gst', 'ipft', 'sebi_toc', 'stamp_duty', 'stt', 'transaction_charges')


def fetch_charges_report(app_id: str, access_token: str, *, from_date: str, to_date: str) -> dict:
    """FYERS's ACTUAL charges, one entry per traded day in the range: {'YYYY-MM-DD' (IST): {'total', 'turnover',
    brokerage, gst, ipft, sebi_toc, stamp_duty, stt, transaction_charges}}."""
    from datetime import timezone, timedelta
    ist = timezone(timedelta(hours=5, minutes=30))
    resp = _report('charges_history', app_id, access_token, 'charges_history',
                   {'from_date': from_date, 'to_date': to_date})
    out = {}
    for r in (resp.get('data') or []):
        try:
            day = datetime.fromtimestamp(float(r.get('trade_date')) / 1000.0, ist).date().isoformat()
            row = {k: round(float(r.get(k) or 0.0), 2) for k in _CHARGE_KEYS}
            row['total'] = round(float(r.get('total') or 0.0), 2)
            row['turnover'] = round(float(r.get('turnover') or 0.0), 2)
        except (TypeError, ValueError):
            continue
        if day in out:                                  # FYERS may send one row per segment for a day: add them up
            out[day] = {k: round(out[day].get(k, 0.0) + v, 2) for k, v in row.items()}
        else:
            out[day] = row
    return out


TRADE_HISTORY_MAX_PAGES = 50


class TradeList(list):
    """A list of fills that also says whether it is known to be incomplete (`truncated`)."""
    truncated = False


def fetch_trade_history(app_id: str, access_token: str, *, from_date: str, to_date: str,
                        max_pages: int = TRADE_HISTORY_MAX_PAGES) -> TradeList:
    """Executed fills in the date range from FYERS's trade history (all platforms): a list of {order_id, trade_id,
    symbol, side (1 buy / -1 sell), qty, price, value, time 'DD-Mon-YYYY hh:mm:ss' IST, product}. Paged 100 a page.
    A fill is counted once (same trade number on the same order), and reading stops at an empty page or one that adds
    nothing new (FYERS answers an out-of-range page with no rows; a server that ignored the page number would repeat
    page 1). A short page is NOT taken as the last one.
    `.truncated` is True when the page cap was reached with a full page - the list is then known to be incomplete."""
    out, seen = TradeList(), set()
    for page in range(1, max_pages + 1):
        resp = _report('tradehistory', app_id, access_token, 'tradehistory',
                       {'from_date': from_date, 'to_date': to_date, 'page_no': page, 'page_size': 100})
        rows = resp.get('data') or []
        added = 0
        for r in rows:
            if not isinstance(r, dict):
                continue
            key = (str(r.get('tradeNumber') or ''), str(r.get('orderNumber') or ''), str(r.get('symbol') or ''))
            if not key[0]:                              # no trade number: the whole fill is its own key
                key += (str(r.get('orderDateTime')), str(r.get('traded_qty')), str(r.get('trade_price')), str(r.get('side')))
            if key in seen:
                continue
            seen.add(key)
            try:
                out.append({'order_id': str(r.get('orderNumber') or ''), 'trade_id': str(r.get('tradeNumber') or ''),
                            'symbol': str(r.get('symbol') or ''),
                            'side': int(r.get('side') or 0), 'qty': int(float(r.get('traded_qty') or 0)),
                            'price': float(r.get('trade_price') or 0.0), 'value': float(r.get('trade_value') or 0.0),
                            'time': str(r.get('orderDateTime') or ''), 'product': str(r.get('product_type') or '')})
                added += 1
            except (TypeError, ValueError):
                continue
        if not rows or not added:                       # an empty page, or nothing new: the end (never "fewer than 100")
            break
        if page == max_pages:
            out.truncated = True
    return out


def fetch_tradebook_fills(app_id: str, access_token: str, *, protective: bool = True, strict: bool = True) -> list:
    """Every fill on the account TODAY from FYERS's trade book (all platforms), one governed read:
    [{order_id, symbol 'NSE:X-EQ', side (1 buy / -1 sell), qty, price, product 'INTRADAY', tag (FYERS's '1:' prefix
    removed)}]. A row that cannot be read as a fill (no quantity, no price, not a number) raises OrderError: the
    caller (the loss limit's relief) must never work from a partly understood book."""
    fy = _model(app_id, access_token)
    # protective=False (the loss limit's relief): with the breaker open the read fails at once - no relief, the old
    # rule - instead of adding calls to a broker that is already failing.
    resp = _call('tradebook', app_id, fy.tradebook, protective=protective, retries=0)
    if not isinstance(resp, dict) or resp.get('s') != 'ok':
        raise OrderError(str((resp if isinstance(resp, dict) else {}).get('message', 'tradebook failed'))[:160])
    rows = resp.get('tradeBook')
    if not isinstance(rows, list):
        raise OrderError('tradebook: no trade list in the reply')
    out = []
    for t in rows:
        try:
            out.append(_tradebook_fill(t))
        except OrderError:
            if strict:
                raise
            continue                                    # strict=False (swing adoption list): an odd row is skipped
    return out


def _tradebook_fill(t) -> dict:
    """One trade-book row as a fill; OrderError when it cannot be read."""
    import math
    try:
        raw_qty = t.get('tradedQty')
        if isinstance(raw_qty, bool) or float(raw_qty) != int(float(raw_qty)):
            raise ValueError('not a whole number of shares')       # 10.5 must never be read as 10
        side, qty, price = int(t.get('side')), int(float(raw_qty)), float(t.get('tradePrice'))
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise OrderError('tradebook: a fill could not be read')
    if side not in (1, -1) or qty <= 0 or not math.isfinite(price) or price <= 0 or not t.get('symbol') \
            or 'orderTag' not in t or not t.get('productType'):
        raise OrderError('tradebook: a fill could not be read')   # (no tag field = can't tell whose fill it is)
    return {'order_id': str(t.get('orderNumber') or ''), 'symbol': str(t.get('symbol')), 'side': side,
            'qty': qty, 'price': price, 'product': str(t.get('productType') or '').upper(),
            'tag': str(t.get('orderTag') or '').split(':', 1)[-1]}


def fetch_tradebook_tags(app_id: str, access_token: str) -> dict:
    """{broker order id: orderTag (FYERS's '1:' prefix removed)} for TODAY's fills, from the trade book (the trade
    history carries no tag). The app's orders are tagged rr... (intraday) and sw... (swing)."""
    resp = _report('tradebook', app_id, access_token, 'tradebook')
    return {str(t.get('orderNumber') or ''): str(t.get('orderTag') or '').split(':', 1)[-1]
            for t in (resp.get('tradeBook') or []) if isinstance(t, dict) and t.get('orderNumber')}


class LegNotAStop(OrderError):
    """The protective stop is no longer a working stop at the broker (it triggered and became a limit order,
    or it is not pending) - there is nothing to modify as a stop."""


def modify_stop_leg(app_id: str, access_token: str, broker_order_id: str, *, row: dict | None,
                    qty: int | None = None, trigger: float | None = None, symbol: str | None = None) -> None:
    """Modify a protective STOP leg using its ACTUAL type at the broker (`row` = its fetch_orderbook entry).
      type 3 (SL-M)    -> type 3 with the new trigger (if any) and/or qty;
      type 4 (SL-L)    -> type 4 with stopPrice AND limitPrice: when the trigger moves, the limit moves with it so
                          the protection gap FYERS applied is kept; when only qty changes, the current prices are
                          sent back unchanged (FYERS requires limitPrice for a stop-limit modify);
      anything else    -> LegNotAStop (e.g. it triggered and is now a type-1 limit: not ours to re-price).
    FYERS docs (modify single order): `id` + `type` mandatory, limitPrice for Limit/StopLimit, stopPrice for
    Stop/StopLimit; only pending orders can be modified."""
    if not row or row.get('status') != 'pending':
        raise LegNotAStop('the stop order is not working at the broker')
    try:
        t = int(row.get('type')) if row.get('type') is not None else 3
    except (TypeError, ValueError):
        t = 3
    if t == 3:
        modify_live_order(app_id, access_token, broker_order_id, order_type=3, stop_price=trigger, qty=qty,
                          symbol=symbol)
        return
    if t != 4:
        raise LegNotAStop(f'the stop has become a type-{t} order at the broker (it has triggered)')
    sp, lp = row.get('stop_price'), row.get('limit_price')
    if not sp or not lp:
        raise OrderError('the broker did not report the stop-limit prices; not modified')
    sp, lp = float(sp), float(lp)
    if trigger is not None:
        gap = lp - sp                                   # negative for a sell stop (limit below the trigger)
        sp, lp = float(trigger), float(trigger) + gap
    modify_live_order(app_id, access_token, broker_order_id, order_type=4, stop_price=sp, limit_price=lp,
                      qty=qty, symbol=symbol)


def fetch_intraday_candles(app_id: str, access_token: str, *, symbol: str, day: str, minutes: int) -> list:
    """Real exchange candles for ONE session from the FYERS history API: [(epoch_utc, o, h, l, c, v), ...]
    at the requested bar size (1, 5 or 15 minutes), 09:15-15:30 IST only. Read-only market data; works for
    any NSE symbol and any day in the last year, whether or not the scanner was watching it."""
    from datetime import datetime, timedelta, timezone
    fy = _model(app_id, access_token)
    data = {'symbol': symbol, 'resolution': str(int(minutes)), 'date_format': '1',
            'range_from': day, 'range_to': day, 'cont_flag': '1'}
    resp = _call('history', app_id, lambda: fy.history(data=data), retries=0, data=True)
    if not isinstance(resp, dict) or resp.get('s') not in ('ok', 'no_data'):
        raise OrderError(str((resp or {}).get('message', 'history failed'))[:160])
    ist = timezone(timedelta(hours=5, minutes=30))
    out = []
    for c in (resp.get('candles') or []):
        try:
            at = datetime.fromtimestamp(int(c[0]), ist)
        except (TypeError, ValueError, OSError):
            continue
        hm = at.hour * 60 + at.minute
        if at.date().isoformat() == day and 9 * 60 + 15 <= hm < 15 * 60 + 30:
            out.append((int(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4]), int(c[5])))
    return sorted(out)


def fetch_daily_bars(app_id: str, access_token: str, *, symbol: str, days: int = 360) -> list:
    """Daily bars for `symbol` over the last `days` calendar days: [[day, o, h, l, c, v], ...] oldest first.
    For background jobs only: it queues for the (small) market-data allowance rather than failing fast."""
    from datetime import datetime, timedelta, timezone
    fy = _model(app_id, access_token)
    end = datetime.now(timezone.utc).date()
    out = {}
    while days > 0:                                   # FYERS: at most 366 days per daily request
        span = min(days, 360)
        frm = end - timedelta(days=span)
        data = {'symbol': symbol, 'resolution': 'D', 'date_format': '1', 'range_from': frm.isoformat(),
                'range_to': end.isoformat(), 'cont_flag': '1'}
        resp = _call('history_daily', app_id, lambda d=data: fy.history(data=d), retries=1, data=True, block=True)
        if not isinstance(resp, dict) or resp.get('s') not in ('ok', 'no_data'):
            raise OrderError(str((resp or {}).get('message', 'daily history failed'))[:160])
        for c in (resp.get('candles') or []):
            try:
                d = datetime.fromtimestamp(int(c[0]), timezone.utc).date().isoformat()
                out[d] = [d, float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5])]
            except (TypeError, ValueError, IndexError, OSError):
                continue
        end, days = frm - timedelta(days=1), days - span
    return [out[d] for d in sorted(out)]


def fetch_orderbook(app_id: str, access_token: str, *, protective: bool = True) -> dict:
    """{broker_order_id -> {status, traded_price, tag}} for the day. `tag` is our client orderTag — used
    to reconcile orphan orders (placed but not recorded) back to their local row. Read-only."""
    fy = _model(app_id, access_token)
    resp = _call('orderbook', app_id, fy.orderbook, protective=protective, retries=0)   # polled every pass: fail fast
    if not isinstance(resp, dict) or resp.get('s') != 'ok':
        raise OrderError(str((resp or {}).get('message', 'orderbook failed'))[:160])
    out = {}
    for o in (resp.get('orderBook') or []):
        oid = str(o.get('id') or '')
        if not oid:
            continue
        # FYERS prefixes the returned orderTag ('1:' for user tags, '2:' for internal) — strip it so it
        # matches the tag we sent (docs: order-book get-orders).
        out[oid] = {'status': _FY_STATUS.get(o.get('status'), 'pending'),
                    # the raw code too: 1 Canceled and 7 Expired both read as 'cancelled' above, and a swing DAY order
                    # that EXPIRED unfilled is tried again next session while one the user cancelled is not
                    # (fyers.in/api-docs/v3/api/trading/order-book/get-orders: 1 Canceled ... 6 Pending, 7 Expired)
                    'raw_status': o.get('status'), 'message': str(o.get('message') or '')[:160],
                    'traded_price': o.get('tradedPrice') or o.get('tradePrice') or None,
                    'tag': (o.get('orderTag') or '').split(':', 1)[-1],
                    'qty': o.get('qty'), 'filled_qty': o.get('filledQty') or 0,
                    'symbol': o.get('symbol'), 'side': o.get('side'), 'product': o.get('productType'),
                    'source': o.get('source'),
                    # The order's ACTUAL type and prices at the broker. FYERS converts our SL-M stop (type 3) into a
                    # stop-limit (type 4) with a protection limit, and a triggered stop into a plain limit (type 1)
                    # - verified on the owner's account 2026-12-16. A modify must use these, not what we sent.
                    'type': o.get('type'), 'limit_price': o.get('limitPrice'), 'stop_price': o.get('stopPrice'),
                    # when it was placed: 'DD-MMM-YYYY hh:mm:ss' in IST (fyers.in/api-docs/v3 order book)
                    'placed_at': o.get('orderDateTime')}
    return out


# FYERS returns one netPositions row per (symbol, productType) (docs: api-docs/v3 trading/positions, row
# field `productType`; appendix product-types: CNC, INTRADAY, MARGIN, MTF). The intraday engine must only see
# its OWN product rows: a same-day swing CNC buy or sell of the same stock is a separate position that the
# square-off, kill switch and exit sizing must never net against. A row with no productType (never seen from
# FYERS; older test doubles) is treated as intraday.
INTRADAY_PRODUCTS = ('INTRADAY', 'MARGIN', 'CO', 'BO')
EQUITY_INTRADAY_PRODUCTS = ('INTRADAY', 'CO', 'BO')     # cash-equity intraday (no carried-forward MARGIN/NRML)
DELIVERY_PRODUCTS = ('CNC', 'MTF')


def _read_positions(app_id: str, access_token: str, *, protective: bool = True) -> list:
    fy = _model(app_id, access_token)
    resp = _call('positions', app_id, fy.positions, protective=protective, retries=0)
    if not isinstance(resp, dict) or resp.get('s') != 'ok':
        raise OrderError(str((resp or {}).get('message', 'positions failed'))[:160])
    return list(resp.get('netPositions') or [])


def _positions_by_symbol(rows: list, products) -> dict:
    out = {}
    for p in rows:
        prod = str(p.get('productType') or 'INTRADAY').upper()
        if prod not in products:
            continue
        sym = (p.get('symbol') or '').replace('NSE:', '').replace('-EQ', '')
        if not sym:
            continue
        # Docs: netPositions[].realized_profit / unrealized_profit / pl (total) / netQty / ltp.
        row = {'net_qty': p.get('netQty', p.get('qty', 0)), 'last_price': p.get('ltp'),
               'realized': p.get('realized_profit'), 'unrealized': p.get('unrealized_profit'),
               'buy_avg': p.get('buyAvg'), 'sell_avg': p.get('sellAvg'), 'net_avg': p.get('netAvg')}
        try:   # sanity: a figure larger than the whole position's value is not believable; nor is a price <= 0
            if row['unrealized'] is not None and row['last_price'] is not None:
                ltp = float(row['last_price'])
                gross = abs(float(row['net_qty'] or 0)) * ltp
                if ltp <= 0:
                    row['unrealized'] = 0.0
                elif abs(float(row['unrealized'])) > gross:
                    row['unrealized'] = None            # worked out below instead
        except (TypeError, ValueError):
            row['unrealized'] = None
        if row['unrealized'] is None:
            # Not in every reply: worked out as (last price - net average) x net quantity.
            try:
                nq, ltp, avg = float(row['net_qty'] or 0), row['last_price'], row['net_avg']
                row['unrealized'] = round((float(ltp) - float(avg)) * nq, 2) if (nq and ltp and avg) else 0.0
            except (TypeError, ValueError):
                row['unrealized'] = None
        prev = out.get(sym)
        if prev is not None:                      # two allowed products of one symbol: add them up
            for k in ('net_qty', 'realized', 'unrealized'):
                row[k] = float(prev.get(k) or 0) + float(row.get(k) or 0)
            row['net_qty'] = int(row['net_qty'])
        out[sym] = row
    return out


def fetch_positions(app_id: str, access_token: str, *, products=INTRADAY_PRODUCTS) -> dict:
    """{bare symbol -> {net_qty, last_price, realized, unrealized}} from today's net positions, for the given
    product types only (default: the intraday products). Read-only. `realized`/`unrealized` are the broker's
    own P&L for the position (₹), used to reconcile live P&L against FYERS instead of recomputing it."""
    return _positions_by_symbol(_read_positions(app_id, access_token), products)


def fetch_delivery_holdings(app_id: str, access_token: str) -> dict:
    """{NSE:XXX-EQ -> shares} the user holds for DELIVERY at the broker: demat + T1 holdings (FYERS
    `holdings`, per row start-of-day `quantity`) plus today's net CNC position (bought minus sold today). Read-only; for the swing strategy.
    Field names from fyers.in/api-docs/v3/api/account/holdings (rows: symbol, quantity, remainingQuantity,
    qty_t1, holdingType HLD|T1)."""
    # NOT protective: a swing read must never bypass an open breaker the way the intraday stop/exit path may.
    fy = _model(app_id, access_token)
    resp = _call('holdings', app_id, fy.holdings, protective=False, retries=0)
    if not isinstance(resp, dict) or resp.get('s') not in ('ok', 'no_data'):
        raise OrderError(str((resp or {}).get('message', 'holdings failed'))[:160])
    out: dict = {}
    for h in (resp.get('holdings') or []):
        sym = str(h.get('symbol') or '')
        if not sym:
            continue
        # Start-of-day `quantity`, NOT remainingQuantity: the docs define remainingQuantity as quantity minus what
        # was sold today, and today's sells are already in the CNC net position added below (counting them in
        # both would subtract a same-day sale twice). qty_t1 is not added: T1 shares are listed as their own
        # rows (holdingType 'T1') - unverified against a real account. The docs define qty_t1 only as "Quantity t+1
        # day", so a T1 row may carry its shares there instead: the larger of the two is taken per row - never their
        # sum, which would count a T1 row whose `quantity` already holds them twice (an over-count could sell shares
        # that are not there; an under-count only holds a sale or a buy back).
        try:
            q = max(int(h.get('quantity') or 0), int(h.get('qty_t1') or 0))
            out[sym] = out.get(sym, 0) + q
        except (TypeError, ValueError):
            continue
    for bare_sym, p in _positions_by_symbol(_read_positions(app_id, access_token, protective=False),
                                            DELIVERY_PRODUCTS).items():
        sym = f'NSE:{bare_sym}-EQ'
        out[sym] = out.get(sym, 0) + int(p.get('net_qty') or 0)
    return {k: v for k, v in out.items() if v > 0}


_HIST_STATUS = {'executed': 'filled', 'traded': 'filled', 'filled': 'filled', 'rejected': 'rejected',
                'cancelled': 'cancelled', 'canceled': 'cancelled', 'expired': 'cancelled'}
_TRADED_QTY_KEYS = ('tradedQty', 'tradedqty', 'filledQty', 'filled_qty')


def _history_status(raw) -> str | None:
    """A FYERS order status as text ('Executed', 'Rejected', ...) or as the order-book code (1 cancelled,
    2 filled, 4/6 pending, 5 rejected, 7 expired) -> filled | rejected | cancelled | pending; None when it is
    not recognised."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int) or (isinstance(raw, str) and raw.strip().isdigit()):
        return _FY_STATUS.get(int(raw))
    return _HIST_STATUS.get(str(raw or '').strip().lower())


def fetch_order_history(app_id: str, access_token: str, *, symbol: str, from_date: str, to_date: str) -> dict:
    """{broker order id -> {status, traded_qty, traded_price}} for `symbol` between two dates (YYYY-MM-DD),
    from FYERS Order History (SDK fyersModel.orderhistory; docs fyers.in/api-docs/v3/api/reports/order-history:
    list under 'data'; per row id_fyers, status as a string e.g. 'Executed' / 'Rejected' / 'Cancelled',
    tradedQty (the sample spells it tradedqty), traded_price). Rows carry NO orderTag, so an order can only be
    matched by the id the broker returned. Unlike the order book, this covers past days. Read-only.
    status is None when it is not recognised, and traded_qty is None when the row has no traded-quantity
    field: the caller must not settle an order on either. Field names from the docs only - not yet checked
    against a real account, hence the defensive reads."""
    fy = _model(app_id, access_token)
    data = {'symbol': symbol, 'from_date': from_date, 'to_date': to_date, 'page_no': 1, 'page_size': 100,
            'segment_type': '1', 'exchange_type': '0', 'status': '0'}
    resp = _call('order_history', app_id, lambda: fy.orderhistory(data=data), retries=0)
    if not isinstance(resp, dict) or resp.get('s') not in ('ok', 'no_data'):
        raise OrderError(str((resp or {}).get('message', 'order history failed'))[:160])
    out = {}
    for r in (resp.get('data') or []):
        if not isinstance(r, dict):
            continue
        oid = str(r.get('id_fyers') or r.get('id') or '')
        if not oid:
            continue
        key = next((k for k in _TRADED_QTY_KEYS if r.get(k) is not None), None)
        px = r.get('traded_price', r.get('tradedPrice'))
        try:
            out[oid] = {'status': _history_status(r.get('status')),
                        'traded_qty': int(r[key]) if key else None,
                        'traded_price': float(px) if px else None}
        except (TypeError, ValueError):
            continue
    return out


# Short-TTL balance cache (per app_id): the live capital cap reads funds every tick/user/pass; without a
# cache that alone can breach the free-plan per-minute limit. Shared via Valkey across the order-engine /
# web / scanner pods when VALKEY_URL is set, with an in-process fallback when it isn't (or Valkey is down).
_FUNDS_CACHE: dict[str, tuple[float, float]] = {}
_FUNDS_LOCK = threading.Lock()


def _funds_cache_get(app_id: str, ttl: float) -> float | None:
    c = _valkey_client()
    if c is not None:
        try:
            v = c.get(f'funds:{app_id}')   # Valkey enforces the TTL itself (SETEX)
            return float(v) if v is not None else None
        except Exception:
            pass   # Valkey down -> fall through to in-process
    with _FUNDS_LOCK:
        hit = _FUNDS_CACHE.get(app_id)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
    return None


def _funds_cache_set(app_id: str, val: float, ttl: float) -> None:
    c = _valkey_client()
    if c is not None:
        try:
            c.setex(f'funds:{app_id}', int(max(1, ttl)), val)
            return
        except Exception:
            pass
    with _FUNDS_LOCK:
        _FUNDS_CACHE[app_id] = (time.monotonic(), val)


def invalidate_funds(app_id: str) -> None:
    """Drop the cached balance (call right after a fill/exit so the next sizing sees fresh buying power)."""
    c = _valkey_client()
    if c is not None:
        try:
            c.delete(f'funds:{app_id}')
        except Exception:
            pass
    with _FUNDS_LOCK:
        _FUNDS_CACHE.pop(app_id, None)
    with _MARGIN_LOCK:   # cached margins carry the available balance too
        for k in [k for k in _MARGIN_CACHE if k[0] == app_id]:
            _MARGIN_CACHE.pop(k, None)


_FUNDS_READS: dict = {'day': None, 'n': {}}       # FYERS funds calls today, per app (quota visibility)


def _count_funds_read(app_id: str) -> None:
    """Count every real FYERS funds call. The funds page does not say which rate-limit bucket it is in, so
    reads are kept on demand (before an entry, after an account event) and the day's total is logged."""
    from datetime import date
    today = date.today().isoformat()
    if _FUNDS_READS['day'] != today:
        if _FUNDS_READS['day'] is not None and _FUNDS_READS['n']:
            print(f"[funds] FYERS funds reads on {_FUNDS_READS['day']}: {dict(_FUNDS_READS['n'])}")
        _FUNDS_READS['day'], _FUNDS_READS['n'] = today, {}
    n = _FUNDS_READS['n'][app_id] = _FUNDS_READS['n'].get(app_id, 0) + 1
    if n % 25 == 0:
        print(f'[funds] FYERS funds reads today for {app_id[:6]}…: {n}')


def funds_reads_today(app_id: str) -> int:
    return int(_FUNDS_READS['n'].get(app_id, 0)) if _FUNDS_READS['day'] else 0


_FUNDS_EVENT_AT: dict = {}                        # app id -> monotonic time of the last event-driven refresh
FUNDS_EVENT_DEBOUNCE = 30.0


def funds_changed(app_id: str) -> bool:
    """An order or trade happened on the account (the app's or a manual one, reported by the order socket):
    drop the cached balance so the next on-demand read is fresh - at most once per 30 s per account. No
    broker call is made here."""
    now = time.monotonic()
    if now - _FUNDS_EVENT_AT.get(app_id, -1e9) < FUNDS_EVENT_DEBOUNCE:
        return False
    _FUNDS_EVENT_AT[app_id] = now
    invalidate_funds(app_id)
    invalidate_broker_pnl(app_id)      # the positions read behind it is re-taken by the next engine pass
    return True


def fetch_funds(app_id: str, access_token: str, *, max_age: float | None = None) -> float:
    """Available trading balance (₹) from the broker, for live position sizing + eligibility. CACHED for
    `max_age` seconds (default FYERS_FUNDS_TTL), shared across pods via Valkey, to protect the free-plan
    quota. Raises OrderError if the broker call fails and nothing is cached."""
    ttl = _FUNDS_TTL if max_age is None else max_age
    cached = _funds_cache_get(app_id, ttl)
    if cached is not None:
        return cached
    fy = _model(app_id, access_token)
    _count_funds_read(app_id)
    resp = _call('funds', app_id, fy.funds)
    if not isinstance(resp, dict) or resp.get('s') != 'ok':
        raise OrderError(str((resp or {}).get('message', 'funds lookup failed'))[:160])
    rows = resp.get('fund_limit') or []
    avail = clear = None
    for r in rows:
        title = (r.get('title') or '').lower()
        amt = r.get('equityAmount', r.get('amount'))
        if amt is None:
            continue
        if 'available' in title:
            avail = float(amt)
        elif 'clear' in title:
            clear = float(amt)
    val = avail if avail is not None else clear
    if val is None:
        raise OrderError('Could not read available balance from the broker.')
    val = round(float(val), 2)
    _funds_cache_set(app_id, val, ttl)
    return val


def fetch_day_capital(app_id: str, access_token: str) -> tuple[float, str]:
    """The account's trading capital for TODAY from FYERS funds (docs: https://fyers.in/api-docs/v3/api/account/funds/,
    rows `fund_limit[]` = {id, title, equityAmount, commodityAmount}; look rows up by title, as the docs advise):
      "Limit at start of the day" (id 9)  - "cash balance at the start of the day"  <- used
      "Clear Balance" (id 3)              - cash in the ledger, EXCLUDING pledged collateral
    Neither "Total Balance" (id 1) nor "Available Balance" (id 10 = Total - Utilized) is used: both include
    pledged collateral, which is not cash. A cash figure of 0 or less is returned as 0 (no intraday trading
    that day), not replaced by a figure that holds collateral.
    Returns (amount, which figure). Not cached here: the caller stores one value per day.
    Raises OrderError when the broker can't be read or shows neither cash row."""
    fy = _model(app_id, access_token)
    resp = _call('funds', app_id, fy.funds)
    if not isinstance(resp, dict) or resp.get('s') != 'ok':
        raise OrderError(str((resp or {}).get('message', 'funds lookup failed'))[:160])
    found = {}
    for r in resp.get('fund_limit') or []:
        title = (r.get('title') or '').strip().lower()
        amt = r.get('equityAmount', r.get('amount'))
        try:
            found[title] = float(amt)
        except (TypeError, ValueError):
            continue
    for want in ('limit at start of the day', 'clear balance'):
        val = found.get(want)
        if val is not None:
            return round(max(0.0, val), 2), want
    raise OrderError('Could not read the account cash balance from the broker.')


# Broker-sourced P&L (#9/#10): realized + unrealized + net straight from FYERS, so live insights are the
# broker's truth, not our recomputation. Quota-bounded: the ENGINE warms this (one positions call per TTL
# window via broker_pnl_snapshot); the WEB reads broker_pnl_cached, which makes NO broker call.
_PNL_TTL = float(os.getenv('FYERS_PNL_TTL', '45'))
_PNL_CACHE: dict[str, tuple[float, dict]] = {}
_PNL_LOCK = threading.Lock()


def _pnl_cache_get(app_id: str, ttl: float) -> dict | None:
    import json
    c = _valkey_client()
    if c is not None:
        try:
            v = c.get(f'brokerpnl:{app_id}')
            return json.loads(v) if v else None
        except Exception:
            pass
    with _PNL_LOCK:
        hit = _PNL_CACHE.get(app_id)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
    return None


_PNL_SHOW_SECONDS = 15 * 60          # the Trades banner keeps showing the last figure this long (with its time)
_PNL_SHOWN: dict[str, dict] = {}


def _pnl_cache_set(app_id: str, snap: dict, ttl: float) -> None:
    import json
    snap = {**snap, 'as_of': datetime.utcnow().isoformat()}
    c = _valkey_client()
    if c is not None:
        try:
            c.setex(f'brokerpnl:{app_id}', int(max(1, ttl)), json.dumps(snap))
            # A separate, longer-lived copy for DISPLAY only: the decision cache above is dropped on every
            # order event and expires in seconds, which made the Trades banner vanish and reappear.
            c.setex(f'brokerpnl-shown:{app_id}', _PNL_SHOW_SECONDS, json.dumps(snap))
            return
        except Exception:
            pass
    with _PNL_LOCK:
        _PNL_CACHE[app_id] = (time.monotonic(), snap)
        _PNL_SHOWN[app_id] = snap


def invalidate_broker_pnl(app_id: str) -> None:
    """Drop the cached intraday positions/P&L snapshot (an order or trade happened on the account)."""
    c = _valkey_client()
    if c is not None:
        try:
            c.delete(f'brokerpnl:{app_id}')
        except Exception:
            pass
    with _PNL_LOCK:
        _PNL_CACHE.pop(app_id, None)


def broker_pnl_snapshot(app_id: str, access_token: str, *, max_age: float | None = None) -> dict:
    """INTRADAY P&L from FYERS (intraday product rows only; swing CNC positions are excluded):
    {realized, unrealized, total, ts, per_symbol}. Reads net positions ONCE
    (governed) and caches the result (Valkey, shared across pods) for `max_age` seconds. Called by the
    ENGINE to warm the cache. Raises OrderError if the broker read fails and nothing is cached."""
    ttl = _PNL_TTL if max_age is None else max_age
    snap = _pnl_cache_get(app_id, ttl)
    if snap is not None:
        return snap
    raw = _read_positions(app_id, access_token)
    pos = _positions_by_symbol(raw, INTRADAY_PRODUCTS)
    # Cash-equity intraday only (NSE *-EQ, INTRADAY/CO/BO): what the daily loss limit and the manual-position
    # checks use, so a carried-forward F&O (MARGIN/NRML) position can never trip the limit at the open.
    eq = _positions_by_symbol([r for r in raw if str(r.get('symbol') or '').startswith('NSE:')
                               and str(r.get('symbol') or '').endswith('-EQ')], EQUITY_INTRADAY_PRODUCTS)
    realized = round(sum(float(v.get('realized') or 0.0) for v in pos.values()), 2)
    unreal = round(sum(float(v.get('unrealized') or 0.0) for v in pos.values()), 2)
    snap = {'realized': realized, 'unrealized': unreal, 'total': round(realized + unreal, 2),
            'ts': time.time(),
            'eq_total': round(sum(float(v.get('realized') or 0.0) + float(v.get('unrealized') or 0.0)
                                  for v in eq.values()), 2),
            # FYERS's own figures for the cash-equity intraday book (gross: FYERS reports no charges here) - what
            # the Trades page shows as the authoritative P&L, and what the per-symbol parity check compares with.
            'eq_realized': round(sum(float(v.get('realized') or 0.0) for v in eq.values()), 2),
            'eq_unrealized': round(sum(float(v.get('unrealized') or 0.0) for v in eq.values()), 2),
            'eq_per_symbol': {k: {'realized': round(float(v.get('realized') or 0.0), 2),
                                  'unrealized': round(float(v.get('unrealized') or 0.0), 2),
                                  'net_qty': int(v.get('net_qty') or 0), 'ltp': v.get('last_price')}
                              for k, v in eq.items()},
            'eq_net': {k: int(v.get('net_qty') or 0) for k, v in eq.items()},
            'per_symbol': {k: {'realized': v.get('realized'), 'unrealized': v.get('unrealized'),
                               'net_qty': int(v.get('net_qty') or 0)}
                           for k, v in pos.items()}}
    _pnl_cache_set(app_id, snap, ttl)
    return snap


def broker_pnl_cached(app_id: str) -> dict | None:
    """Read-only, for DISPLAY: the last broker P&L snapshot the engine wrote (up to 15 minutes old, carrying
    `as_of`), or None if there is none. Makes NO broker call. Decisions (loss limit, manual positions) never
    use this: they use the short-lived cache through broker_pnl_snapshot."""
    import json
    c = _valkey_client()
    if c is not None:
        try:
            v = c.get(f'brokerpnl-shown:{app_id}')
            if v:
                return json.loads(v)
        except Exception:
            pass
    with _PNL_LOCK:
        snap = _PNL_SHOWN.get(app_id)
    if snap and snap.get('as_of'):
        try:
            if (datetime.utcnow() - datetime.fromisoformat(snap['as_of'])).total_seconds() <= _PNL_SHOW_SECONDS:
                return snap
        except ValueError:
            pass
    return _pnl_cache_get(app_id, _PNL_TTL)


# The user's own UNFILLED intraday orders placed directly in FYERS (one book, 2026-12-16), as last seen by the
# engine's order-book read: shown read-only under Working orders. Shared across pods via Valkey; in-memory otherwise.
_MANUAL_WORKING_TTL = 120
_MANUAL_WORKING: dict = {}


def set_manual_working(user_id, items: list) -> None:
    import json
    val = {'as_of': datetime.utcnow().isoformat(), 'items': list(items or [])}
    with _PNL_LOCK:
        _MANUAL_WORKING[str(user_id)] = val
    c = _valkey_client()
    if c is not None:
        try:
            c.set(f'manual-working:{user_id}', json.dumps(val), ex=_MANUAL_WORKING_TTL)
        except Exception:
            pass


def manual_working(user_id) -> list:
    """Read-only, no broker call: [] when none were seen in the last two minutes."""
    import json
    val = None
    c = _valkey_client()
    if c is not None:
        try:
            v = c.get(f'manual-working:{user_id}')
            val = json.loads(v) if v else None
        except Exception:
            val = None
    if val is None:
        with _PNL_LOCK:
            val = _MANUAL_WORKING.get(str(user_id))
    try:
        if not val or (datetime.utcnow() - datetime.fromisoformat(val['as_of'])).total_seconds() > _MANUAL_WORKING_TTL:
            return []
    except (KeyError, ValueError, TypeError):
        return []
    return list(val.get('items') or [])


# The margin a given (symbol, qty, side) needs barely moves minute to minute, but the engine asks for it on
# every pass (~5s) for every candidate signal, including ones it then skips. Uncached, a handful of
# lingering signals alone can use up the per-minute API allowance that stops and exits also depend on.
_MARGIN_TTL = float(os.getenv('FYERS_MARGIN_TTL', '45'))
_MARGIN_CACHE: dict[tuple, tuple[float, dict]] = {}
_MARGIN_LOCK = threading.Lock()


def fetch_order_margin(app_id: str, access_token: str, *, symbol: str, qty: int, side: str,
                       product: str = 'INTRADAY') -> dict:
    key = (app_id, symbol, int(qty), side, product)
    with _MARGIN_LOCK:
        hit = _MARGIN_CACHE.get(key)
        if hit and time.time() - hit[0] < _MARGIN_TTL:
            return dict(hit[1])
    out = _fetch_order_margin(app_id, access_token, symbol=symbol, qty=qty, side=side, product=product)
    with _MARGIN_LOCK:
        if len(_MARGIN_CACHE) > 2000:
            _MARGIN_CACHE.clear()
        _MARGIN_CACHE[key] = (time.time(), out)
    return dict(out)


def _fetch_order_margin(app_id: str, access_token: str, *, symbol: str, qty: int, side: str,
                        product: str = 'INTRADAY') -> dict:
    """Real broker margin for ONE intraday order, via the FYERS Multi-order Margin Calculator.

    This is the *actual* per-stock INTRADAY margin (so leverage/eligibility come from FYERS, not a
    made-up multiplier). The calculator is NOT wrapped in the Python SDK, so we call the v3 REST
    endpoint directly with the same ``{app_id}:{access_token}`` auth the SDK uses. This is the one REST
    call we own, so it honours the documented 429 headers (X-Retry-After-Ms / Retry-After) precisely.
    Returns {'margin_total': ₹ this order needs, 'margin_avail': ₹ available balance}.
    Raises OrderError on any failure — the caller skips the trade (we never trade on an unknown pool).

    Note (documented FYERS behaviour): the calculator does not validate product eligibility, so a
    non-MIS stock still returns an INTRADAY margin. We approximate eligibility via the implied
    leverage (notional / margin_total) in the caller — see docs/PAPER_LIVE_PARITY.md."""
    import requests
    url = 'https://api-t1.fyers.in/api/v3/multiorder/margin'
    body = {'data': [{
        'symbol': symbol, 'qty': int(qty), 'side': 1 if side == 'LONG' else -1, 'type': 2,
        'productType': product, 'limitPrice': 0.0, 'stopPrice': 0.0, 'stopLoss': 0.0, 'takeProfit': 0.0,
    }]}
    headers = {'Authorization': f'{app_id}:{access_token}', 'Content-Type': 'application/json'}
    br = _breaker(app_id)
    attempt = 0
    while True:
        br.before()
        _gov(app_id).acquire()
        try:
            resp = requests.post(url, json=body, timeout=_CALL_TIMEOUT, headers=headers)
        except Exception as e:
            br.fail(type(e).__name__)
            raise OrderError(f'margin: {type(e).__name__}: {e}'[:160]) from e
        if resp.status_code == 429:
            br.fail('429')
            wait = _retry_after_seconds(resp.headers)
            if attempt < 2:
                attempt += 1
                time.sleep(min(wait if wait is not None else _backoff(attempt), _MAX_BACKOFF))
                continue
            raise RateLimited('margin: rate-limited by broker (429)')
        if resp.status_code >= 500:
            br.fail(f'{resp.status_code}')
            if attempt < 2:
                attempt += 1
                time.sleep(_backoff(attempt))
                continue
            raise BrokerUnavailable(f'margin: broker {resp.status_code}')
        try:
            j = resp.json()
        except Exception as e:
            br.fail('parse')
            raise OrderError(f'margin: bad response: {e}'[:160]) from e
        if not isinstance(j, dict) or j.get('s') != 'ok':
            raise OrderError(str((j or {}).get('message', 'margin lookup failed'))[:160])
        d = j.get('data') or {}
        mt, ma = d.get('margin_total'), d.get('margin_avail')
        if mt is None or ma is None:
            raise OrderError('margin response missing margin_total/margin_avail')
        br.ok()
        return {'margin_total': round(float(mt), 2), 'margin_avail': round(float(ma), 2)}


def _retry_after_seconds(headers) -> float | None:
    """Prefer the documented X-Retry-After-Ms (milliseconds), fall back to Retry-After (seconds)."""
    try:
        ms = headers.get('X-Retry-After-Ms') or headers.get('x-retry-after-ms')
        if ms is not None:
            return max(0.0, float(ms) / 1000.0)
        sec = headers.get('Retry-After') or headers.get('retry-after')
        if sec is not None:
            return max(0.0, float(sec))
    except (TypeError, ValueError):
        return None
    return None


def cancel_live_order(app_id: str, access_token: str, broker_order_id: str) -> None:
    """Cancel a working order at the broker. User-initiated or engine square-off."""
    fy = _model(app_id, access_token)
    resp = _call('cancel_order', app_id, lambda: fy.cancel_order({'id': broker_order_id}), protective=True)
    if not isinstance(resp, dict) or resp.get('s') != 'ok':
        raise OrderError(str((resp or {}).get('message', 'Broker rejected the cancel'))[:160])


def square_off_live(app_id: str, access_token: str, *, symbol: str, side: str, qty: int,
                    order_tag: str | None = None) -> str:
    """Exit a live position with an opposite MARKET order. Engine square-off / kill-switch / manual Close."""
    fy = _model(app_id, access_token)
    data = {'symbol': symbol, 'qty': int(qty), 'type': 2,            # market
            'side': -1 if side == 'LONG' else 1,                     # opposite of the entry
            'productType': 'INTRADAY', 'limitPrice': 0, 'stopPrice': 0,
            'validity': 'DAY', 'disclosedQty': 0, 'offlineOrder': False}
    if order_tag:
        data['orderTag'] = order_tag
    resp = _call('square_off', app_id, lambda: fy.place_order(data), sends_order=True, protective=True)
    if not isinstance(resp, dict) or resp.get('s') != 'ok' or not resp.get('id'):
        raise OrderError(str((resp or {}).get('message', 'Broker rejected the square-off'))[:160])
    return str(resp['id'])
