"""Tick store (Scanner Architecture v2 — P1).

The raw WebSocket tick stream is the source of truth. This module:
  • captures every tick to an append-only newline-JSON log — NON-BLOCKING, so a slow/down store can
    never stall the live engine (bounded queue, a full queue DROPS and counts; the reconciler/backfill
    recovers the gap — the "degrade-to-backfill, never block" rule);
  • rolls the log up to an object store (local FS for tests; OCI object storage in prod);
  • derives bars at any resolution from stored ticks (tick-time driven, deterministic);
  • provides a read-through history cache (store first; a `fetch_fn` fallback — e.g. FYERS REST — only
    on a miss, then persisted; prior-session data is immutable so it's cached forever);
  • computes gap / completeness reports so a replay is only trusted when the day is whole.

Self-contained and DB-free (works inside the scanner subprocess / a per-owner Job). Everything here is
deterministic and unit-tested; the live tap and the OCI backend are flagged off until verified live.
"""
from __future__ import annotations

import json
import os
import queue
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from .models import Candle, Tick
from .utils import IST, bar_start


# --------------------------------------------------------------------------- serialization
def tick_to_json(t: Tick) -> str:
    """One compact newline-JSON record. `t` is epoch seconds (exchange time) — the authoritative clock."""
    return json.dumps({
        's': t.symbol, 't': int(t.time.timestamp()), 'p': t.price, 'v': t.daily_volume,
        'a': t.avg_trade_price or 0, 'b': t.bid_price or 0, 'k': t.ask_price or 0,
    }, separators=(',', ':'))


def json_to_tick(line: str) -> Tick:
    d = json.loads(line)
    return Tick(symbol=d['s'], price=d['p'], time=datetime.fromtimestamp(int(d['t']), IST),
                daily_volume=int(d.get('v') or 0), avg_trade_price=d.get('a') or 0,
                bid_price=d.get('b') or 0, ask_price=d.get('k') or 0)


# --------------------------------------------------------------------------- object store
class ObjectStore:
    """Minimal blob interface. LocalObjectStore (FS) backs tests and the PVC hot path; an OCI
    implementation (same interface) backs durable prod storage — wired + verified separately."""
    def put(self, key: str, data: bytes) -> None: raise NotImplementedError
    def get(self, key: str) -> Optional[bytes]: raise NotImplementedError
    def list(self, prefix: str) -> list[str]: raise NotImplementedError

    def put_file(self, key: str, path) -> None:
        """Store a file's content. Backends override this to stream it; the default reads it whole."""
        self.put(key, Path(path).read_bytes())


class LocalObjectStore(ObjectStore):
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _p(self, key: str) -> Path:
        return self.root / key

    def put(self, key: str, data: bytes) -> None:
        p = self._p(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + '.tmp')
        tmp.write_bytes(data)
        tmp.replace(p)   # atomic — never a half-written blob

    def put_file(self, key: str, path) -> None:
        import shutil
        p = self._p(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + '.tmp')
        shutil.copyfile(path, tmp)
        tmp.replace(p)

    def get(self, key: str) -> Optional[bytes]:
        p = self._p(key)
        return p.read_bytes() if p.exists() else None

    def list(self, prefix: str) -> list[str]:
        base = self._p(prefix)
        if not base.exists():
            return []
        return sorted(str(q.relative_to(self.root)) for q in base.rglob('*') if q.is_file())


class ParObjectStore(ObjectStore):
    """Durable OCI Object Storage via a Pre-Authenticated Request (PAR) URL + plain `requests`.

    We do NOT use the `oci` SDK: it conflicts with fyers-apiv3's aiohttp pin (see requirements.txt), and
    it's heavy for the free-tier A1 image. A bucket-scoped PAR (AnyObjectReadWrite + object listing) is a
    single bearer URL — grants object put/get/list on the ticks bucket ONLY, nothing else — injected as
    the env secret RADAR_TICKSTORE_PAR. Same put/get/list contract as Local, so roll_up / read_ticks /
    replay_stream use it unchanged. (The PAR URL is a bearer credential: store it as a k8s Secret and
    rotate per its terraform expiry.)"""
    def __init__(self, par_url: str):
        import requests
        self._requests = requests
        # PAR for a bucket ends at the objects root `.../b/<bucket>/o/`; objects are PUT/GET at <base><key>.
        self.base = par_url if par_url.endswith('/o/') else par_url.rstrip('/') + '/o/'

    def put(self, key: str, data: bytes) -> None:
        r = self._requests.put(self.base + key, data=data, timeout=180)
        r.raise_for_status()

    def put_file(self, key: str, path) -> None:
        # Streamed from disk: a day's gzipped log is ~50-90 MB and must not sit in the scanner's memory.
        size = Path(path).stat().st_size
        with open(path, 'rb') as fh:
            r = self._requests.put(self.base + key, data=fh, timeout=600,
                                   headers={'Content-Length': str(size)})
        r.raise_for_status()

    def get(self, key: str) -> Optional[bytes]:
        r = self._requests.get(self.base + key, timeout=180)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.content

    def list(self, prefix: str) -> list[str]:
        # Best-effort: a bucket PAR exposes the listing endpoint at the `/o` root. roll_up/boot-restore
        # don't need list (they address a known key); the backtest can enumerate days it wants instead.
        import json as _json
        root = self.base[:-1] if self.base.endswith('/') else self.base   # '.../o'
        try:
            r = self._requests.get(root, params={'prefix': prefix}, timeout=60)
            if r.status_code >= 400:
                return []
            return sorted(o.get('name', '') for o in _json.loads(r.content).get('objects', []) if o.get('name'))
        except Exception:
            return []


def make_object_store(tickstore_dir: str | Path | None = None):
    """The durable archive store: OCI Object Storage via a PAR when RADAR_TICKSTORE_PAR is configured
    (prod), else a local-FS store beside the tickstore (dev / tests). No new dependency — PAR uses the
    `requests` lib already in requirements, so the oci-SDK/aiohttp conflict is avoided entirely."""
    import os
    par = os.environ.get('RADAR_TICKSTORE_PAR')
    if par:
        return ParObjectStore(par)
    root = Path(tickstore_dir or os.environ.get('RADAR_TICKSTORE_DIR')
                or (Path(__file__).resolve().parent.parent / 'data' / 'tickstore'))
    return LocalObjectStore(root / 'archive')


# --------------------------------------------------------------------------- tick log
def _day_str(d: date | datetime) -> str:
    return (d.date() if isinstance(d, datetime) else d).isoformat()


class TickLog:
    """Append-only, NON-BLOCKING tick writer. `append()` only enqueues; a daemon thread writes. A full
    queue drops (and counts) rather than block the live feed. One newline-JSON file per IST day.

    The day's file is SHARED by every scanner process on the volume, so lines are written whole: each
    batch of complete lines goes out in one `os.write` on an O_APPEND descriptor (a buffered text handle
    flushes at arbitrary byte counts and two processes could splice each other's lines). All file access
    is under one lock - `flush()`/`roll_up()` run on other threads than the writer."""

    _BATCH_BYTES = 64 * 1024

    def __init__(self, root: str | Path, *, max_queue: int = 100_000, flush_every: int = 500):
        self.root = Path(root)
        (self.root / 'ticks').mkdir(parents=True, exist_ok=True)
        self._q: queue.Queue = queue.Queue(maxsize=max_queue)
        self._flush_every = flush_every
        self.dropped = 0            # ticks dropped under backpressure (reconciler backfills these)
        self.written = 0
        self.write_errors = 0       # failed writes (disk full, volume gone) - counted in `dropped` too
        self.last_write_mono = None  # time.monotonic() of the last successful write (health check)
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._fds: dict[str, int] = {}
        self._buf: dict[str, list] = {}
        self._buf_bytes: dict[str, int] = {}
        self._thread = threading.Thread(target=self._run, name='ticklog', daemon=True)
        self._thread.start()

    def path_for(self, day: str) -> Path:
        return self.root / 'ticks' / f'{day}.ndjson'

    def append(self, tick: Tick) -> None:
        """Hot path. Never blocks: a full queue drops the tick and increments `dropped`."""
        try:
            self._q.put_nowait(tick)
        except queue.Full:
            self.dropped += 1

    def stats(self) -> dict:
        """Counters for the pipeline-health check (never raises)."""
        import time as _t
        age = None if self.last_write_mono is None else round(_t.monotonic() - self.last_write_mono, 1)
        return {'written': self.written, 'dropped': self.dropped, 'write_errors': self.write_errors,
                'queued': self._q.qsize(), 'last_write_age_s': age}

    # ---- file access (call with self._lock held)
    def _fd(self, day: str) -> int:
        fd = self._fds.get(day)
        if fd is None:
            fd = os.open(self.path_for(day), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o664)
            self._fds[day] = fd
            for old in [d for d in self._fds if d < day]:     # an earlier day's file is finished
                self._write_out(old)
                try:
                    os.close(self._fds.pop(old))
                except OSError:
                    pass
        return fd

    def _add(self, tick: Tick) -> None:
        day = _day_str(tick.time)
        line = tick_to_json(tick) + '\n'
        self._buf.setdefault(day, []).append(line)
        self._buf_bytes[day] = self._buf_bytes.get(day, 0) + len(line)
        if self._buf_bytes[day] >= self._BATCH_BYTES:
            self._write_out(day)

    def _write_out(self, day: str) -> None:
        lines = self._buf.pop(day, None)
        self._buf_bytes.pop(day, None)
        if not lines:
            return
        data = ''.join(lines).encode('utf-8')
        try:
            fd = self._fd(day)
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            self.written += len(lines)
            import time as _t
            self.last_write_mono = _t.monotonic()
        except Exception:
            self.dropped += len(lines)      # a write failure degrades to a gap, never crashes the feed
            self.write_errors += 1

    def _write_all(self) -> None:
        for day in list(self._buf):
            self._write_out(day)

    def _run(self) -> None:
        pending = 0
        while not (self._stop.is_set() and self._q.empty()):
            try:
                tick = self._q.get(timeout=0.25)
            except queue.Empty:
                with self._lock:
                    self._write_all()
                pending = 0
                continue
            try:
                with self._lock:
                    self._add(tick)
                    pending += 1
                    if pending >= self._flush_every:
                        self._write_all()
                        pending = 0
            except Exception:
                self.dropped += 1   # a bad tick degrades to a gap, never crashes the feed

    def flush(self) -> None:
        """Write out everything queued so far (best-effort; safe from any thread)."""
        with self._lock:
            for _ in range(self._q.qsize()):
                try:
                    tick = self._q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._add(tick)
                except Exception:
                    self.dropped += 1
            self._write_all()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self.flush()
        with self._lock:
            for fd in self._fds.values():
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._fds.clear()

    def roll_up(self, day: str, store: ObjectStore) -> int:
        """Ship a day's tick log to the object store, GZIPPED (idempotent overwrite). Returns compressed
        bytes shipped (0 when there is nothing to ship or another scanner process is shipping it right
        now). ndjson ticks compress ~5-10x, so a full ~460MB day becomes ~50-90MB - keeping the archive
        well within OCI Always-Free Object Storage. `read_ticks(store=)` transparently gunzips.

        Memory-bounded: the log is compressed in 1 MB pieces to a temp file on the same volume and that
        file is streamed to the store (`put_file`). It used to read the whole day and compress it in memory
        (~600 MB at the close, in each scanner process that shares the file, every 30 minutes - inside a
        1.5 GiB pod). Only one process ships a given day at a time (a non-blocking file lock); the other
        skips, since they would upload the same file."""
        import gzip
        import shutil
        self.flush()
        p = self.path_for(day)
        if not p.exists():
            return 0
        lock_path = p.with_name(p.name + '.rollup.lock')
        try:
            import fcntl
        except ImportError:                       # non-POSIX dev box: no cross-process lock
            fcntl = None
        with open(lock_path, 'a') as lk:
            if fcntl is not None:
                try:
                    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    return 0                      # another scanner process is shipping this day
            _clean_stale_rollup_temps(p.parent)
            tmp = p.with_name(p.name + f'.{os.getpid()}.gz.tmp')
            try:
                with open(p, 'rb') as src, gzip.open(tmp, 'wb', compresslevel=6) as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                store.put_file(f'ticks/{day}.ndjson.gz', tmp)
                return tmp.stat().st_size
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass


ROLLUP_TEMP_MAX_AGE_SECONDS = 3600


def _clean_stale_rollup_temps(ticks_dir: Path) -> int:
    """Remove roll-up temp files (`*.<pid>.gz.tmp`) left by a process killed mid-roll-up (each is up to ~90 MB
    on the volume). Age-based, so a file another process is writing right now (another day's roll-up) is kept.
    Never raises; returns how many were removed."""
    import time
    n = 0
    try:
        for f in Path(ticks_dir).glob('*.gz.tmp'):
            try:
                if time.time() - f.stat().st_mtime > ROLLUP_TEMP_MAX_AGE_SECONDS:
                    f.unlink()
                    n += 1
            except OSError:
                continue
    except OSError:
        pass
    return n


def read_ticks(root: str | Path, day: str, symbol: Optional[str] = None,
               store: Optional[ObjectStore] = None) -> Iterator[Tick]:
    """Yield the day's ticks (optionally one symbol) in FILE (append) order — which is ~exchange time, as
    the writer appends ticks as they arrive.

    STREAMS the log line-by-line and yields each tick immediately — a full session is millions of ticks /
    hundreds of MB, so the old read_text().splitlines() + accumulate + sort loaded the whole file (and a
    second list copy) into memory and OOM-killed the completeness/fidelity tools. `derive_bars` re-sorts
    its input, so minor out-of-order never affects bar building; order-sensitive consumers get the
    append (≈time) order."""
    p = Path(root) / 'ticks' / f'{day}.ndjson'

    def _lines() -> Iterator[str]:
        if p.exists():
            with p.open(encoding='utf-8') as fh:
                yield from fh                       # streamed; the file is never read whole
        elif store is not None:
            import io
            blob = store.get(f'ticks/{day}.ndjson.gz')   # archive is gzipped (OCI free-tier footprint)
            if blob:
                import gzip
                # Decompressed line by line: the whole day unpacked is ~500 MB (and its split lines more).
                with io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(blob)), encoding='utf-8') as fh:
                    yield from fh
            else:
                blob = store.get(f'ticks/{day}.ndjson')   # back-compat: uncompressed archive
                if blob:
                    with io.TextIOWrapper(io.BytesIO(blob), encoding='utf-8') as fh:
                        yield from fh

    needle = f'"s":"{symbol}"' if symbol else None
    for ln in _lines():
        if not ln.strip():
            continue
        if needle and needle not in ln:            # cheap pre-filter before JSON parse
            continue
        try:
            t = json_to_tick(ln)
        except (ValueError, KeyError):
            continue
        if symbol and t.symbol != symbol:
            continue
        yield t


# --------------------------------------------------------------------------- derive bars (multi-res)
def derive_bars(ticks: Iterable[Tick], interval_minutes: int) -> list[Candle]:
    """Aggregate ticks into OHLCV candles at `interval_minutes`, bucketed by each tick's exchange time
    (never wall-clock). Volume per bar = (cumulative daily volume at bar end) − (cumulative at prior bar
    end), matching the live LiveCandleBuilder. Deterministic: same ticks → same bars, every time."""
    buckets: dict[datetime, list[Tick]] = {}
    for t in sorted(ticks, key=lambda x: x.time):
        buckets.setdefault(bar_start(t.time, interval_minutes), []).append(t)
    out: list[Candle] = []
    prev_cum = None
    for at in sorted(buckets):
        bt = buckets[at]
        prices = [x.price for x in bt]
        cum_end = bt[-1].daily_volume
        vol = (cum_end - prev_cum) if (prev_cum is not None and cum_end >= prev_cum) else (
            cum_end - bt[0].daily_volume if cum_end >= bt[0].daily_volume else 0)
        prev_cum = cum_end
        try:
            out.append(Candle(at=at, open=prices[0], high=max(prices), low=min(prices),
                              close=prices[-1], volume=max(0, int(vol))))
        except (ValueError, TypeError):
            continue
    return out


def _bucket_volume(cum_end, prev_cum, first_dv):
    """Per-bar volume = cumulative-daily-volume delta — identical rule to derive_bars()."""
    if prev_cum is not None and cum_end >= prev_cum:
        return cum_end - prev_cum
    if cum_end >= first_dv:
        return cum_end - first_dv
    return 0


def stream_bars(root, day: str, interval_minutes: int, store=None):
    """MEMORY-BOUNDED bar derivation: stream the day's tick log ONCE and yield (symbol, Candle) as each
    per-symbol bar completes, holding only one partial bar per symbol — never all ticks. Reproduces
    derive_bars() exactly (same slot bucketing + cumulative-volume delta), so replay stays faithful while
    fitting the scanner's memory at boot (the batch path OOMs on ~5M ticks in a 1.5Gi pod). Relies on the
    append log being per-symbol time-ordered (it is — exchange ticks arrive monotonically per symbol)."""
    acc: dict = {}   # symbol -> [slot, open, high, low, close, cum_end, first_dv, prev_cum]

    def _emit(a):
        try:
            return Candle(at=a[0], open=a[1], high=a[2], low=a[3], close=a[4],
                          volume=max(0, int(_bucket_volume(a[5], a[7], a[6]))))
        except (ValueError, TypeError):
            return None

    for t in read_ticks(root, day, store=store):
        sl = bar_start(t.time, interval_minutes)
        a = acc.get(t.symbol)
        if a is None:
            acc[t.symbol] = [sl, t.price, t.price, t.price, t.price, t.daily_volume, t.daily_volume, None]
        elif sl == a[0]:
            a[2] = max(a[2], t.price); a[3] = min(a[3], t.price); a[4] = t.price; a[5] = t.daily_volume
        elif sl > a[0]:
            c = _emit(a)
            if c is not None:
                yield (t.symbol, c)
            acc[t.symbol] = [sl, t.price, t.price, t.price, t.price, t.daily_volume, t.daily_volume, a[5]]
        # sl < a[0]: a late/out-of-order tick for a closed slot — skip (rare; append log is time-ordered).
    for sym, a in acc.items():
        c = _emit(a)
        if c is not None:
            yield (sym, c)


def symbols_for_day(root, day: str, store=None) -> set:
    """Distinct symbols in a day's tick log — one streaming pass, ~100 strings. Lets a streaming replay
    build its engine (which skips unknown symbols) without loading any ticks into memory."""
    syms: set = set()
    for t in read_ticks(root, day, store=store):
        syms.add(t.symbol)
    return syms


# --------------------------------------------------------------------------- gaps / completeness
def expected_bar_starts(day: str, interval_minutes: int,
                        session_open: str = '09:15', session_close: str = '15:30') -> list[datetime]:
    """The full grid of bar-start timestamps a complete session should contain."""
    d = date.fromisoformat(day)
    oh, om = (int(x) for x in session_open.split(':'))
    ch, cm = (int(x) for x in session_close.split(':'))
    start = datetime(d.year, d.month, d.day, oh, om, tzinfo=IST)
    end = datetime(d.year, d.month, d.day, ch, cm, tzinfo=IST)
    out, cur = [], start
    while cur < end:
        out.append(cur)
        cur += timedelta(minutes=interval_minutes)
    return out


@dataclass
class Completeness:
    day: str
    interval_minutes: int
    expected: int
    present: int
    missing: list[datetime]

    @property
    def complete(self) -> bool:
        return not self.missing

    @property
    def ratio(self) -> float:
        return (self.present / self.expected) if self.expected else 1.0


def completeness(bars: Iterable[Candle], day: str, interval_minutes: int,
                 session_open: str = '09:15', session_close: str = '15:30') -> Completeness:
    """Which expected bar-starts are missing for a symbol/day — the signal the replay completeness gate
    reads. A non-empty `missing` means backfill before trusting replay."""
    have = {c.at for c in bars}
    exp = expected_bar_starts(day, interval_minutes, session_open, session_close)
    missing = [ts for ts in exp if ts not in have]
    return Completeness(day=day, interval_minutes=interval_minutes, expected=len(exp),
                        present=len(exp) - len(missing), missing=missing)


# --------------------------------------------------------------------------- bar store + read-through
class BarStore:
    """Object-store-backed derived-bar cache, one blob per (symbol, interval, day): JSON of OHLCV rows.
    DB-free so it runs in the scanner subprocess; the queryable Oracle mirror is an observability concern
    (deferred). Historical days are immutable → cached forever."""

    def __init__(self, store: ObjectStore):
        self.store = store

    def _key(self, symbol: str, interval: int, day: str) -> str:
        return f'bars/{interval}m/{day}/{symbol}.json'

    def put(self, symbol: str, interval: int, day: str, bars: list[Candle]) -> None:
        rows = [[int(c.at.timestamp()), c.open, c.high, c.low, c.close, c.volume] for c in bars]
        self.store.put(self._key(symbol, interval, day), json.dumps(rows).encode('utf-8'))

    def get(self, symbol: str, interval: int, day: str) -> Optional[list[Candle]]:
        blob = self.store.get(self._key(symbol, interval, day))
        if blob is None:
            return None
        out = []
        for ts, o, h, l, c, v in json.loads(blob):
            try:
                out.append(Candle(at=datetime.fromtimestamp(int(ts), IST), open=o, high=h, low=l,
                                  close=c, volume=int(v)))
            except (ValueError, TypeError):
                continue
        return out


class HistoryProvider:
    """Read-through history: the store first; `fetch_fn` (e.g. FYERS REST) ONLY on a miss, then the
    result is written back. After a one-time bootstrap, steady-state session starts make zero FYERS
    history calls. `fetch_fn(symbol, interval, day) -> list[Candle]`."""

    def __init__(self, bar_store: BarStore,
                 fetch_fn: Callable[[str, int, str], list[Candle]]):
        self.bars = bar_store
        self.fetch_fn = fetch_fn
        self.hits = 0
        self.misses = 0

    def history(self, symbol: str, interval: int, day: str) -> list[Candle]:
        cached = self.bars.get(symbol, interval, day)
        if cached is not None:
            self.hits += 1
            return cached
        self.misses += 1
        fetched = self.fetch_fn(symbol, interval, day) or []
        if fetched:
            self.bars.put(symbol, interval, day, fetched)   # write-through; immutable history cached forever
        return fetched

    def invalidate(self, symbol: str, interval: int, day: str) -> None:
        """Corporate action: drop a symbol's cached day so the next read refetches split-adjusted data."""
        # object stores have no delete in this minimal interface; overwrite with empty forces a refetch
        # path only if callers treat [] as miss — so instead we re-fetch and overwrite here.
        fetched = self.fetch_fn(symbol, interval, day) or []
        if fetched:
            self.bars.put(symbol, interval, day, fetched)
