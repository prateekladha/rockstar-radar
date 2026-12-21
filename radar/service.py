"""Session controller: FYERS history baseline, WebSocket updates, candle reconciliation."""
from __future__ import annotations
import csv
import json
import os
import threading
import time
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from .aggregator import LiveCandleBuilder
from .engine import RadarEngine
from .rvol import RvolConfig, baseline_has_data, build_baseline, is_current_baseline
from .smc_engine import SMCEngine
from .health import write_health
from .fyers import (ApiAuthError, ApiError, ApiInputError, ApiPermissionError,
                    ApiProviderError, ApiRateLimitError, FyersAdapter)
from .models import Candle, Signal
from .selecting import read_selection
from typing import Optional
from .utils import IST, ROOT, bar_start, market_dt, now_ist, signal_bar_minutes


# Revised copies of one official candle the journal keeps (beyond the first): FYERS revises a bar rarely (a late
# trade report), so a few cover it while a misbehaving feed cannot grow the journal without bound.
MAX_CANDLE_REVISIONS = 3


def _ohlcv(bar: Candle) -> tuple:
    return (float(bar.open), float(bar.high), float(bar.low), float(bar.close), float(bar.volume or 0))


class SessionJournal:
    def __init__(self, day: date):
        self.day = day
        self.root = ROOT / 'output'
        self.root.mkdir(exist_ok=True)
        # Per-scanner suffix (e.g. 'u1') so concurrent broker-owners keep separate audit CSVs and a
        # clean restore-on-restart. Empty for the single-user app → unchanged filenames.
        self.suffix = os.environ.get('RADAR_SCANNER_ID', '').strip()
        self.lock = threading.RLock()
        self.bar_ids = set()
        self.anchor_ids = set()
        # (symbol, bar start) -> the OHLCV last journalled for it, and how many revised copies were appended
        self.bar_last: dict = {}
        self.bar_revs: dict = {}

    def _fn(self, kind: str) -> str:
        return f'{kind}_{self.day}{("_" + self.suffix) if self.suffix else ""}.csv'

    @property
    def candles_path(self) -> Path:
        return self.root / self._fn('fy_history_candles')

    @property
    def events_path(self) -> Path:
        return self.root / self._fn('signals')

    def _write(self, filename: str, header: list[str], row: list):
        path = self.root / filename
        with self.lock:
            new = not path.exists() or path.stat().st_size == 0
            with path.open('a', newline='', encoding='utf-8') as file:
                writer = csv.writer(file)
                if new:
                    writer.writerow(header)
                writer.writerow(row)

    def event(self, sig: Signal):
        self._write(self._fn('signals'),
                    ['time_ist','symbol','side','status','score','last_seen_price','rvol',
                     'orb_level','note','entry','stop','target','estimated_net_rr',
                     'delivered_time_ist','detection_lag_seconds'],
                    [sig.time, sig.symbol, sig.side, sig.state, sig.score,
                     sig.price, sig.rvol, sig.level, sig.note, sig.entry, sig.stop,
                     sig.target, sig.net_rr, sig.delivered_time_ist, sig.detection_lag_seconds])

    def anchor(self, symbol: str, observed: datetime):
        if symbol in self.anchor_ids:
            return
        self.anchor_ids.add(symbol)
        delay = round((observed - market_dt(self.day, '09:20')).total_seconds(), 1)
        self._write(self._fn('or_anchor_delays'),
                    ['symbol','ready_time_ist','delay_from_0920_seconds'],
                    [symbol, observed.isoformat(), delay])

    def remember_copy(self, symbol: str, bar: Candle) -> None:
        """A copy already in the journal (read back by a restore): later fetches are compared with the latest one."""
        with self.lock:
            key = (symbol, bar.at)
            self.bar_ids.add(key)
            if key in self.bar_last and self.bar_last[key] != _ohlcv(bar):
                self.bar_revs[key] = self.bar_revs.get(key, 0) + 1
            self.bar_last[key] = _ohlcv(bar)

    def candle(self, symbol: str, bar: Candle, ingested_at: datetime | None = None):
        """Journal an official candle. The first copy of a bar is always written. A later copy is written only when
        FYERS REVISED it (different OHLCV), at most MAX_CANDLE_REVISIONS times per bar: the live reconcile loop
        corrects SMC with every copy it fetches, and the resume replays these rows in arrival order so a resumed
        SMC ends on the same copy. (The ORB engine keeps the first official copy of a bar, live and in replay.)"""
        key = (symbol, bar.at)
        ohlcv = _ohlcv(bar)
        with self.lock:
            if key in self.bar_ids:
                last = self.bar_last.get(key)
                if last is None or last == ohlcv or self.bar_revs.get(key, 0) >= MAX_CANDLE_REVISIONS:
                    return
                self.bar_revs[key] = self.bar_revs.get(key, 0) + 1
            self.bar_ids.add(key)
            self.bar_last[key] = ohlcv
        # `ingested_at_ist` (last column, added for the v2 resume): when the live loop took this official
        # candle in. Readers go by column name, so the extra column is invisible to them; on a file started
        # before this column existed the value simply lands past the header and is still found by resume.
        self._write(self._fn('fy_history_candles'),
                    ['bar_start_ist','symbol','open','high','low','close','volume','ingested_at_ist'],
                    [bar.at.isoformat(),symbol,bar.open,bar.high,bar.low,bar.close,bar.volume,
                     (ingested_at or now_ist()).isoformat()])


def cache_path(day: date, bar_minutes: int = 5, length: int | None = None):
    """Baselines are per bar width — a 1-minute median is roughly a fifth of a 5-minute one — and per
    RVOL lookback: a baseline of the last 5 sessions is not one of the last 10.

    Both are in the filename so flipping `use_one_minute_candles`, or one owner's scanner using another
    lookback (`rvol_length` reaches each scanner per owner), cannot silently reuse the other setting's
    cache and divide every RVOL by the wrong number. `length=None` is the pre-lookback name (read only, for
    replays of days recorded before it).
    """
    tail = '' if length is None else f'_L{int(length)}'
    return ROOT / 'data' / f'baseline_{day.isoformat()}_{int(bar_minutes)}m{tail}.json'


def smc_seed_days(config: dict) -> int:
    """Calendar days of prior-session history the SMC engine is seeded with (`smc_seed_days`, default 90 = about
    60 sessions; audit S-B1/S-A10). The swing structure, its trailing extremes and ta.atr(200) need far more than
    the old 5 days to equal the long chart the owner reads (5 days: swing trend different on ~21% of ticks, ATR
    biased). Kept <= 100: FYERS serves up to 100 days of minute data per request (one request per symbol)."""
    try:
        return max(5, min(100, int(config.get('smc_seed_days', 90) or 90)))
    except (TypeError, ValueError, AttributeError):
        return 90


def smc_cache_path(day: date, bar_minutes: int = 5):
    """SMC historical candles cache path (per bar width and session date)."""
    # .jsonl: compact one-line-per-symbol records (iter_smc_cache); the old .json files are pruned, never read
    return ROOT / 'data' / f'smc_history_{day.isoformat()}_{int(bar_minutes)}m.jsonl'


def _prior_only(candles: list, day: date) -> list:
    """The SMC seed is PRIOR sessions only. A history request that ends at today's 09:15 can also return
    today's first bar - unfinished when fetched during it - and a bar in the seed is never replaced by its live
    copy (process_candle drops a bar it already holds), so today's volume would stay short all day."""
    return [c for c in candles if c.at.date() < day]


def restore_today_from_local_logs(engine: RadarEngine, journal: SessionJournal,
                                  observed_at: datetime | None = None) -> tuple[int, int]:
    """Restore *historical only* candles and events from today's local CSVs.

    There is deliberately no Tick restoration, no live signals, and no replay of
    previous ORB confirmations: stale signals must never be resurrected as trades.
    Never accepts candles from a different day, selected universe or an unfinished bar.
    """
    observed = (observed_at or now_ist()).astimezone(IST)
    candles_path = journal.candles_path
    events_path = journal.events_path
    restored_candles = 0
    restored_events = 0
    bar_delta = timedelta(minutes=engine.bar_minutes)
    or_start = market_dt(journal.day, engine.config['open_range_start'])
    or_end = or_start + timedelta(minutes=engine.or_minutes)
    if candles_path.exists():
        # errors='replace': a bad byte (a torn write, a disk error) spoils one row - rejected below - not the boot
        with candles_path.open(newline='', encoding='utf-8', errors='replace') as source:
            for row in csv.DictReader(source):
                try:
                    symbol = row['symbol']
                    if symbol not in engine.states:
                        continue
                    at = datetime.fromisoformat(row['bar_start_ist']).astimezone(IST)
                    if at.date() != journal.day or at + bar_delta > observed:
                        continue
                    candle = Candle(at, float(row['open']), float(row['high']),
                                    float(row['low']), float(row['close']), int(row['volume']))
                    if min(candle.open, candle.high, candle.low, candle.close) <= 0 or candle.volume < 0:
                        continue
                    st = engine.states[symbol]
                    key = int(at.timestamp())
                    remember = getattr(journal, 'remember_copy', None)
                    if remember is not None:
                        remember(symbol, candle)            # the latest copy on file: what a re-fetch is compared with
                    else:
                        journal.bar_ids.add((symbol, candle.at))
                    if key in st.completed:
                        continue                            # the ORB engine keeps the FIRST official copy
                    st.completed[key] = candle
                    if or_start <= candle.at < or_end:
                        # Rebuild through the engine so a partial window (fewer bars logged than
                        # the range needs) leaves `opening` unset rather than producing a range
                        # that is too narrow and wrong for the rest of the day.
                        st.or_bars[key] = candle
                        opening = engine._build_opening(st)
                        if opening is not None:
                            st.opening = opening
                            st.state = 'RECOVERING'
                            st.reason = ('Opening range restored from local log; '
                                         'awaiting fresh FYERS data')
                            st.score = 0
                            journal.anchor_ids.add(symbol)
                    restored_candles += 1
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue  # A malformed historical line must not crash fresh data collection.

    if events_path.exists():
        def opt_float(v):
            try:
                return float(v) if v not in ('', None) else None
            except (ValueError, TypeError):
                return None
        with events_path.open(newline='', encoding='utf-8', errors='replace') as source:
            for row in csv.DictReader(source):
                try:
                    symbol = row['symbol']
                    when = datetime.fromisoformat(row['time_ist']).replace(tzinfo=IST)
                    if symbol not in engine.states or when.date() != journal.day:
                        continue
                    engine.events.append(Signal(
                        time=row['time_ist'], symbol=symbol, side=row.get('side',''),
                        state=row.get('status',''), score=int(row.get('score') or 0),
                        price=float(row.get('last_seen_price') or 0),
                        rvol=opt_float(row.get('rvol')), note=row.get('note',''),
                        level=float(row.get('orb_level') or 0),
                        entry=opt_float(row.get('entry')), stop=opt_float(row.get('stop')),
                        target=opt_float(row.get('target')),
                        net_rr=opt_float(row.get('estimated_net_rr')),
                        delivered_time_ist=row.get('delivered_time_ist',''),
                        detection_lag_seconds=opt_float(row.get('detection_lag_seconds'))))
                    restored_events += 1
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
    # A stock with a previously confirmed breakout must NOT be confirmed again
    # after restart merely because in-memory confirmed_at was cleared.
    consumed_symbols = {event.symbol for event in engine.events
                        if event.state in ('CONFIRMED', 'RETEST_READY',
                                           'RISK_FAIL', 'FAILED', 'EXPIRED')}
    for symbol in consumed_symbols:
        st = engine.states[symbol]
        st.state = 'SESSION_CONSUMED'
        st.score = 0
        st.reason = ('Earlier completed ORB already recorded today. '
                     'No duplicate trade alerts after restart.')
    engine.events = engine.events[-150:]
    return restored_candles, restored_events


def seed_smc_with_restored_today(engine, smc_engine) -> int:
    """Seed the SMC engine with TODAY's restored bars so its cumulative RVOL survives a mid-session
    restart. restore_today_from_local_logs() restores today's completed candles into the ORB engine
    (engine.states[*].completed) from the local-log CSVs; the SMC warm-up (load_smc_history) deliberately
    loads only PRIOR sessions (up to 09:15), so after a restart the SMC candle buffer holds no morning
    bars and its rvol_from_candles() reads ~0 for the rest of the day — collapsing the SMC confluence /
    ranking (and, before we decoupled it, emptying the SMC radar). We merge today's already-restored bars
    (same local-log source as ORB — no extra FYERS REST) into each SMC symbol's buffer and re-run its
    analysis. Call AFTER load_smc_history so the prior-session history is already loaded. Returns the
    number of symbols seeded. Best-effort: the caller guards it so warm-up never breaks."""
    seeded = 0
    for symbol, st in engine.states.items():
        todays = list(getattr(st, 'completed', {}).values())
        if not todays or symbol not in smc_engine.states:
            continue
        by_ts = {int(c.at.timestamp()): c for c in smc_engine.states[symbol].candles}
        for c in todays:                       # today's restored bars win over any 09:15 boundary overlap
            by_ts[int(c.at.timestamp())] = c
        merged = [by_ts[k] for k in sorted(by_ts)]
        smc_engine.load_historical_candles(symbol, merged)
        seeded += 1
    return seeded


SMC_MIN_CANDLES = 101   # _analyze_symbol hard-returns below this (50+1+50 swing window)


def topup_smc_seed(engine, smc_engine, today: date, config: dict) -> tuple[int, int]:
    """Safety net against a silently-empty SMC radar after a MID-SESSION restart.

    The primary warm-up (`load_smc_history`) normally seeds each symbol with `smc_seed_days` of prior-session
    candles from the on-disk cache. But if that cache load doesn't take on a given boot — e.g. it falls through to
    the live broker fetch and that fetch is rate-limited (the 2026-12-02 outage: 95/100 symbols stuck at
    ~88 candles, below the 101 gate, so `_analyze_symbol` returned early and the radar sat empty) — the
    engine is under-seeded and, before this guard, FAILED SILENTLY.

    For every symbol still below SMC_MIN_CANDLES we re-seed from the SAME on-disk cache (API-free, so no
    rate-limit exposure) merged with today's already-restored bars (`engine.states[*].completed`). The cache is
    read one symbol at a time, and only the under-seeded symbols are parsed. Returns (recovered, still_short).
    Best-effort per symbol; never raises. No-op when nothing is under-seeded."""
    short = [s for s, st in smc_engine.states.items() if len(st.candles) < SMC_MIN_CANDLES]
    if not short:
        return (0, 0)
    print(f'SMC under-seeded: {len(short)} symbol(s) below {SMC_MIN_CANDLES} candles — '
          're-seeding from on-disk cache (API-free)...')
    path = smc_cache_path(today, signal_bar_minutes(config))
    seen = set()

    def _reseed(symbol, cached):
        by_ts = {int(c.at.timestamp()): c for c in smc_engine.states[symbol].candles}
        for cd in cached:                            # prior-session history from cache
            if cd.at.date() >= today:
                continue                             # the seed is prior sessions only (_prior_only)
            by_ts[int(cd.at.timestamp())] = cd
        est = engine.states.get(symbol)
        for c in (getattr(est, 'completed', {}).values() if est else []):   # today's restored bars
            by_ts[int(c.at.timestamp())] = c
        merged = [by_ts[k] for k in sorted(by_ts)]
        if merged:
            smc_engine.load_historical_candles(symbol, merged)

    try:
        for symbol, cached in iter_smc_cache(path, only=set(short)):
            seen.add(symbol)
            _reseed(symbol, cached)
    except Exception as e:
        print(f'  SMC cache re-read failed: {type(e).__name__}: {e}')
    for symbol in short:
        if symbol not in seen:
            _reseed(symbol, [])                      # today's restored bars alone
    recovered = sum(1 for s in short if len(smc_engine.states[s].candles) >= SMC_MIN_CANDLES)
    still_short = len(short) - recovered
    print(f'SMC re-seed: recovered {recovered}/{len(short)}; still short: {still_short}')
    return (recovered, still_short)


# ----------------------------------------------------------------------------------- SMC history cache (compact)
# One line per symbol: "<symbol>\t<JSON {t,o,h,l,c,v: arrays}>". A 90-day seed is ~50 MB for 100 symbols as the old
# one-dict-per-candle JSON, which json.loads held in memory all at once (peak ~250 MB per scanner process); here it is
# written and read one symbol at a time, so a load never holds more than one symbol's candles.

def _smc_cache_line(symbol: str, candles: list) -> str:
    rec = {'t': [int(c.at.timestamp()) for c in candles], 'o': [c.open for c in candles],
           'h': [c.high for c in candles], 'l': [c.low for c in candles], 'c': [c.close for c in candles],
           'v': [c.volume for c in candles]}
    return symbol + '\t' + json.dumps(rec, separators=(',', ':')) + '\n'


def iter_smc_cache(path: Path, only=None):
    """Yield (symbol, candles) from an SMC history cache, ONE symbol at a time (`only`: the symbols wanted; the
    others' lines are skipped unparsed). A legacy whole-file JSON dict ({symbol: [{at, open, ...}]}) is still read.
    Symbols with no candles are skipped."""
    if not path.exists():
        return
    with path.open('r', encoding='utf-8') as fh:
        first = fh.read(1)
        fh.seek(0)
        if first == '{':                                     # legacy format (small: written before the seed grew)
            for symbol, rows in json.load(fh).items():
                if (only is not None and symbol not in only) or not rows:
                    continue
                try:
                    yield symbol, [Candle(at=datetime.fromisoformat(c['at']), open=c['open'], high=c['high'],
                                          low=c['low'], close=c['close'], volume=c['volume']) for c in rows]
                except (KeyError, TypeError, ValueError):
                    continue
            return
        for line in fh:
            symbol, _, body = line.partition('\t')
            if not body or (only is not None and symbol not in only):
                continue
            try:
                r = json.loads(body)
                cs = [Candle(at=datetime.fromtimestamp(t, IST), open=o, high=h, low=lo, close=c, volume=v)
                      for t, o, h, lo, c, v in zip(r['t'], r['o'], r['h'], r['l'], r['c'], r['v'])]
            except (KeyError, TypeError, ValueError):
                continue
            if cs:
                yield symbol, cs


def _smc_line_ok(line: str) -> bool:
    """A complete, readable cache line with candles (a truncated or corrupt line is not 'cached')."""
    symbol, _, body = line.partition('\t')
    if not symbol or not body.endswith('\n'):
        return False
    try:
        r = json.loads(body)
        return bool(r.get('t')) and all(len(r[k]) == len(r['t']) for k in ('o', 'h', 'l', 'c', 'v'))
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def smc_cache_symbols(path: Path) -> set:
    """The symbols an SMC history cache holds with a complete, readable line (one line parsed at a time; a symbol
    whose line is truncated or corrupt is NOT listed, so it is fetched again)."""
    if not path.exists():
        return set()
    with path.open('r', encoding='utf-8') as fh:
        if fh.read(1) == '{':
            fh.seek(0)
            return {s for s, rows in json.load(fh).items() if rows}
        fh.seek(0)
        return {line.partition('\t')[0] for line in fh if _smc_line_ok(line)}


class SmcCacheWriter:
    """Writes an SMC history cache one symbol at a time to a private temporary file next to `path`, then
    replaces `path` atomically (`commit`), so several scanner processes writing the same day's cache never
    interleave or leave a half-written file; the last complete writer wins. `keep_existing`: symbols of the
    current file (compact format) that are not written again are carried over, streamed line by line."""

    def __init__(self, path: Path, keep_existing: bool = True):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        import uuid
        self.tmp = path.with_name(f'{path.name}.{os.getpid()}.{uuid.uuid4().hex[:12]}.tmp')   # private to this writer
        self.fh = self.tmp.open('w', encoding='utf-8')
        self.written: set = set()
        self.keep_existing = keep_existing

    def add(self, symbol: str, candles: list) -> None:
        if candles and symbol not in self.written:
            self.fh.write(_smc_cache_line(symbol, candles))
            self.written.add(symbol)

    def commit(self) -> None:
        """Carry over the current file's other symbols and replace it - under an exclusive lock on a sibling
        `.lock` file, so two scanners committing at once cannot each read the old file and drop the other's
        symbols (a lost update). Only complete, readable lines are carried over."""
        lock = None
        try:
            import fcntl
            lock = open(self.path.with_name(self.path.name + '.lock'), 'a')
            fcntl.flock(lock, fcntl.LOCK_EX)
        except (ImportError, OSError):
            lock = None                      # no lock available: still atomic, last writer wins
        try:
            if self.keep_existing and self.path.exists():
                try:
                    with self.path.open('r', encoding='utf-8') as old:
                        if old.read(1) != '{':
                            old.seek(0)
                            for line in old:
                                sym = line.partition('\t')[0]
                                if sym not in self.written and _smc_line_ok(line):
                                    self.fh.write(line)
                                    self.written.add(sym)
                except OSError:
                    pass
            self.fh.close()
            if self.written:
                os.replace(self.tmp, self.path)
            else:
                self.discard()
        finally:
            if lock is not None:
                try:
                    lock.close()             # releases the lock
                except OSError:
                    pass

    def discard(self) -> None:
        try:
            self.fh.close()
        except Exception:
            pass
        try:
            self.tmp.unlink()
        except OSError:
            pass


def prune_smc_cache(today: date, keep_days: int = 3) -> int:
    """Delete SMC history caches (any format) dated more than `keep_days` before `today`, and temporary files a
    crashed writer left behind over 6 hours ago. A day's cache is ~50 MB; nothing else removes them. Safe with
    several scanners: a file another process already removed is simply skipped. Returns the number removed."""
    import re
    removed = 0
    folder = ROOT / 'data'
    try:
        names = list(folder.glob('smc_history_*'))
    except OSError:
        return 0
    cutoff = today - timedelta(days=keep_days)
    for p in names:
        try:
            if p.name.endswith('.tmp'):
                if time.time() - p.stat().st_mtime > 6 * 3600:
                    p.unlink()
                    removed += 1
                continue
            m = re.match(r'smc_history_(\d{4}-\d{2}-\d{2})_', p.name)
            if m and date.fromisoformat(m.group(1)) < cutoff:
                p.unlink()
                removed += 1
        except (OSError, ValueError):
            continue
    return removed


def _smc_seed_history(adapter, symbol: str, resolution: str, from_dt, to_dt) -> list:
    """One symbol's SMC seed: ONE history request for the whole window (FYERS: up to 100 days of minute data per
    request). If the broker refuses the range, `baseline_history` re-requests it in windows; that is logged and
    counted (SMC_SEED_STATS) - never silent."""
    before = HISTORY_SPLITS['requests']
    candles = baseline_history(adapter, symbol, resolution, from_dt, to_dt, max_days=50)
    extra = HISTORY_SPLITS['requests'] - before
    SMC_SEED_STATS['requests'] += 1 + extra
    if extra:
        SMC_SEED_STATS['split_symbols'] += 1
        print(f'  SMC seed for {symbol}: the broker refused the {(to_dt - from_dt).days}-day range; '
              f'fetched in {extra} windows instead (extra requests).')
    return candles


SMC_SEED_STATS = {'requests': 0, 'split_symbols': 0}


def cache_smc_history(adapter: FyersAdapter, symbols: list[str], day: date,
                      config: dict, force: bool = False) -> dict[str, bool]:
    """Pre-fetch and cache SMC historical candles (for warmup phase).

    Like baselines, this can run before market open to prepare the SMC engine's historical context.
    Caches `smc_seed_days` (default 90) calendar days of candles per symbol for swing detection and structure,
    one symbol at a time (compact lines; see SmcCacheWriter). Old caches are pruned (prune_smc_cache).

    Returns dict[symbol -> bool] indicating which symbols have cached history.
    """
    bar_minutes = signal_bar_minutes(config)
    resolution = str(bar_minutes)
    path = smc_cache_path(day, bar_minutes)
    prune_smc_cache(day)

    # Symbols already cached (names only - nothing is loaded)
    have = smc_cache_symbols(path) if (path.exists() and not force) else set()

    # Fetch the SMC structure seed: smc_seed_days calendar days (default 90, about 60 sessions - FYERS allows up to
    # 100 days of 5-minute data in ONE request, so still one request per symbol)
    from_dt = market_dt(day - timedelta(days=smc_seed_days(config)), '09:15')
    to_dt = market_dt(day, '09:15')
    total = len(symbols)
    writer = SmcCacheWriter(path, keep_existing=not force)
    try:
        for i, symbol in enumerate(symbols, 1):
            if symbol in have:
                continue  # Already cached
            try:
                candles = _prior_only(_smc_seed_history(adapter, symbol, resolution, from_dt, to_dt), day)
                # Only cache symbols that actually returned candles. Persisting an empty
                # list poisons the cache: a later restart loads it as "0 candles" and the
                # SMC engine never reaches its 101-candle minimum, so the radar stays empty
                # for the whole session. Leaving a failed symbol ABSENT lets the next run
                # (or restart) re-fetch it instead.
                if candles:
                    writer.add(symbol, candles)
                    have.add(symbol)
                else:
                    print(f'  Warning: {symbol} has no SMC history available')
            except (ApiRateLimitError, ApiAuthError, ApiPermissionError, ApiProviderError):
                writer.commit()                      # keep what was fetched so far
                raise
            except Exception as e:
                print(f'  SMC history unavailable for {symbol}: {type(e).__name__}: {e}')
                # Do NOT store an empty list — leave the symbol absent so it is re-fetched.
            if i % 10 == 0:
                print(f'  SMC history cached: {i}/{total}')
        writer.commit()
    except BaseException:
        writer.discard()
        raise
    return {sym: True for sym in have}


def load_smc_history(adapter: FyersAdapter, smc_engine: SMCEngine, today: date,
                     config: dict) -> int:
    """Load SMC historical candles into the engine (from cache or fetch).

    First tries to load from cache (created by warmup phase). If cache doesn't exist or is
    incomplete, fetches from broker API. This allows instant loading if warmup was run, or
    graceful fallback if it wasn't. The cache is read, and a fetch written, ONE symbol at a time: after
    `load_historical_candles` the engine keeps only its structure state and the last 150 candles of each
    symbol, never the whole seed.

    Returns number of symbols successfully loaded.
    """
    bar_minutes = signal_bar_minutes(config)
    path = smc_cache_path(today, bar_minutes)
    prune_smc_cache(today)
    loaded = 0
    symbols = list(smc_engine.states.keys())

    # Try to load from cache first (instant if warmup was run)
    if path.exists():
        try:
            print(f'Loading SMC history from cache ({path.name})...')
            for symbol, candles in iter_smc_cache(path, only=set(symbols)):
                candles = _prior_only(candles, today)          # the seed is prior sessions only
                if not candles:
                    continue
                smc_engine.load_historical_candles(symbol, candles)
                loaded += 1
                del candles

            # Only trust the cache if it yielded history for a healthy share of
            # symbols. A cache written by a failed warmup (broker not yet authed /
            # rate-limited) can list every symbol with an empty candle array; blindly
            # returning here would leave the SMC engine with zero context for the whole
            # session (empty radar). When the cache is insufficient, fall through to the
            # live broker fetch below, which also overwrites the poisoned cache.
            min_ok = max(1, len(symbols) // 2)
            if loaded >= min_ok:
                print(f'SMC engine ready: {loaded}/{len(symbols)} symbols loaded from cache')
                return loaded
            print(f'SMC cache insufficient ({loaded}/{len(symbols)} symbols had candles); '
                  f'falling back to live fetch...')

        except Exception as e:
            print(f'SMC cache load failed: {type(e).__name__}: {e}')
            print('Falling back to live fetch...')

    # Fallback: fetch from broker (if cache doesn't exist or failed)
    print(f'Fetching SMC historical data from broker ({bar_minutes}m candles, last {smc_seed_days(config)} days)...')
    resolution = str(bar_minutes)
    from_dt = market_dt(today - timedelta(days=smc_seed_days(config)), '09:15')
    to_dt = market_dt(today, '09:15')

    # Fetched symbols are written to the cache as they arrive (one at a time)
    writer = None
    loaded = 0  # reset: a partial/insufficient cache load above is superseded by this fetch

    for i, symbol in enumerate(symbols, 1):
        try:
            candles = _prior_only(_smc_seed_history(adapter, symbol, resolution, from_dt, to_dt), today)
            if candles:
                smc_engine.load_historical_candles(symbol, candles)
                loaded += 1
                try:
                    if writer is None:
                        # merged with what other scanners cached (only complete, readable lines are kept: a
                        # poisoned or legacy file contributes nothing)
                        writer = SmcCacheWriter(path, keep_existing=True)
                    writer.add(symbol, candles)
                except Exception as e:
                    print(f'  Warning: Could not cache SMC history: {type(e).__name__}: {e}')
            del candles

            if i % 20 == 0:
                print(f'  SMC history loaded: {i}/{len(symbols)}')
        except (ApiAuthError, ApiPermissionError, ApiRateLimitError) as e:
            # The token is invalid/expired, lacks market-data permission, or the daily
            # REST budget is spent — the SAME failure would hit every remaining symbol.
            # Stop now instead of grinding through ~100 doomed calls (this is the
            # "skip the SMC warmup until a valid token exists" guard). The scanner
            # reloads SMC history on its next start, which recycles once the user logs
            # in with a fresh token. Whatever loaded so far is kept, never empties.
            print(f'  SMC history fetch stopped early ({type(e).__name__}); '
                  f'{loaded}/{len(symbols)} loaded. Will reload on next scanner start.')
            break
        except Exception as e:
            # Non-critical - SMC will work with less data, just less accurate initially.
            # Do NOT cache an empty list — leave the symbol absent so a later restart
            # re-fetches it instead of loading zero candles from a poisoned cache.
            print(f'  SMC history unavailable for {symbol}: {type(e).__name__}')
            continue

    # Save fetched data to cache for future use
    if writer is not None:
        try:
            writer.commit()
            print(f'  ✓ Cached SMC history to {path.name} for future restarts')
        except Exception as e:
            writer.discard()
            print(f'  Warning: Could not cache SMC history: {type(e).__name__}: {e}')

    print(f'SMC engine ready: {loaded}/{len(symbols)} symbols have historical context')
    return loaded


def load_existing_baselines(engine: RadarEngine, today: date) -> int:
    """Read local baselines without contacting FYERS during a closed session (and for replays of a past day:
    the baselines that day's live run used). The file for the engine's lookback first; a day recorded before
    baselines were keyed by lookback has only the old file, whose entries (schema 2) are what its live run used."""
    length = engine.rvol_cfg.length
    for path, legacy in ((cache_path(today, engine.bar_minutes, length), False),
                         (cache_path(today, engine.bar_minutes), True)):
        if not path.exists():
            continue
        try:
            cached = json.loads(path.read_text(encoding='utf-8'))
        except (ValueError, OSError):
            continue
        for symbol in engine.states:
            b = cached.get(symbol)
            if is_current_baseline(b, length) or (legacy and b and b.get('v') == 2):
                engine.set_baseline(symbol, b)
        break
    return sum(baseline_has_data(engine.baselines.get(s), engine.rvol_cfg.mode)
               for s in engine.states)


HISTORY_SPLITS = {'requests': 0}   # extra history requests made by baseline_history's window split (logged)


def baseline_history(adapter: FyersAdapter, symbol: str, resolution: str,
                     from_dt: datetime, to_dt: datetime, max_days: int = 25) -> list[Candle]:
    """Prior-session candles for one symbol, re-requested in windows only if the broker refuses.

    The lookback is ~15,000 candles at 1-minute resolution against ~3,000 at 5-minute, and brokers
    cap how wide an intraday history window may be. The full range is attempted first, so nothing
    changes on accounts that accept it; the split costs one extra request and only where needed.
    Only an input/range rejection is retried — an expired token, a missing permission or a rate
    limit must still stop baseline preparation outright rather than become N more identical calls.
    """
    try:
        return adapter.history(symbol, resolution, int(from_dt.timestamp()), int(to_dt.timestamp()))
    except ApiInputError:
        pass
    print(f'  history for {symbol}: the broker refused the {(to_dt - from_dt).days}-day range; re-requesting in '
          f'{max_days}-day windows')
    out: list[Candle] = []
    cursor = from_dt
    while cursor < to_dt:
        end = min(cursor + timedelta(days=max_days), to_dt)
        HISTORY_SPLITS['requests'] += 1
        out.extend(adapter.history(symbol, resolution, int(cursor.timestamp()), int(end.timestamp())))
        cursor = end + timedelta(seconds=1)      # disjoint windows: no double-counted volume
    return sorted(out, key=lambda c: c.at)


def build_baselines(adapter: FyersAdapter, symbols: list[str], day: date,
                    config: dict, force: bool = False, on_progress=None) -> dict[str, dict[str, float]]:
    """Only previous sessions' candles; cached so market-day startup needs no REST warmup.

    Resolution follows the configured signal bar, because RVOL compares a live bar against the
    median of the same clock slot: a 1-minute bar has to be measured against 1-minute history.
    The request count is unchanged (one per symbol) — only the rows per response grow.
    on_progress(done, total) is called as symbols are processed, so a warming scanner can surface
    'X/N symbols ready' before its dashboard is up."""
    bar_minutes = signal_bar_minutes(config)
    resolution = str(bar_minutes)
    # The ORB engine's mode (it is what start_live counts as "ready"); the baseline itself holds both modes.
    rcfg = RvolConfig.from_config(config, mode=config.get('orb_rvol_mode'))
    path = cache_path(day, bar_minutes, rcfg.length)
    stored = json.loads(path.read_text(encoding='utf-8')) if path.exists() and not force else {}
    from_dt = market_dt(day - timedelta(days=40), '00:00')
    to_dt = market_dt(day, '00:00') - timedelta(seconds=1)
    total = len(symbols)
    if on_progress:
        on_progress(0, total)
    for i, symbol in enumerate(symbols, 1):
        if on_progress and (i % 5 == 0 or i == total):
            on_progress(i, total)
        # Reuse only current-schema cache entries; an older format is rebuilt (RVOL now needs the
        # richer {'bar','cum'} baseline, not the old flat per-slot dict).
        if symbol in stored and is_current_baseline(stored.get(symbol), rcfg.length):
            continue
        try:
            candles = baseline_history(adapter, symbol, resolution, from_dt, to_dt)
            baseline = build_baseline(candles, day, rcfg.length)
            stored[symbol] = baseline
            if not baseline_has_data(baseline, rcfg.mode):
                print(f'  Warning: {symbol} lacks enough prior {bar_minutes}m sessions '
                      f'for {rcfg.mode} RVOL (have {baseline.get("sessions", 0)})')
        except (ApiRateLimitError, ApiAuthError, ApiPermissionError, ApiProviderError):
            # A provider block must end ALL history preparation, not become
            # 100 more identical requests and 100 empty baselines.
            path.write_text(json.dumps(stored), encoding='utf-8')
            raise
        except Exception as e:
            print(f'  Baseline unavailable for {symbol}: {type(e).__name__}: {e}')
            stored[symbol] = {}
        if i % 10 == 0:
            path.write_text(json.dumps(stored), encoding='utf-8')
            print(f'  FYERS {bar_minutes}m volume baselines: {i}/{len(symbols)}')
    path.write_text(json.dumps(stored), encoding='utf-8')
    return stored


def selection_archive_path(root, day, scanner_id: str = '') -> Path:
    return Path(root) / 'selections' / f"{day}{('_' + scanner_id) if scanner_id else ''}.json"


def _archive_selection(selection_path: Path, day: date, scanner_id: str = '') -> None:
    """Keep a copy of the day's stock selection beside the tick store. The selection file itself is
    overwritten every morning, and replaying a past day (the fidelity gate) needs the same instruments -
    their prior-session levels decide every target. Only when snapshots are on; never raises."""
    if os.environ.get('RADAR_STATE_SNAPSHOT') != '1':
        return
    try:
        root = os.environ.get('RADAR_TICKSTORE_DIR') or str(
            Path(__file__).resolve().parent.parent / 'data' / 'tickstore')
        dest = selection_archive_path(root, day, scanner_id)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix('.json.tmp')
            tmp.write_bytes(Path(selection_path).read_bytes())
            os.replace(tmp, dest)
    except Exception as e:
        print(f'[snapshot] selection archive skipped (non-critical): {type(e).__name__}: {e}')


def _restore_tick_file_from_archive(ts_dir: str, day) -> None:
    """If today's tick log is missing locally but the off-node archive has it (the volume was lost with its
    node), bring it back. No-op without a configured archive. Raises on failure; callers guard it.

    The archive holds the day gzipped (`TickLog.roll_up`); an uncompressed object is accepted too. The file
    is unpacked in pieces straight to disk: a full day is ~500 MB and this runs at boot in a small pod."""
    import gzip
    import io
    import shutil
    from .tickstore import make_object_store
    if not os.environ.get('RADAR_TICKSTORE_PAR'):
        return
    path = Path(ts_dir) / 'ticks' / f'{day}.ndjson'
    if path.exists() and path.stat().st_size > 0:
        return
    store = make_object_store(ts_dir)
    blob, packed = store.get(f'ticks/{day}.ndjson.gz'), True
    if not blob:
        blob, packed = store.get(f'ticks/{day}.ndjson'), False
    if not blob:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.ndjson.restore')
    with tmp.open('wb') as out:
        if packed:
            with gzip.GzipFile(fileobj=io.BytesIO(blob)) as src:
                shutil.copyfileobj(src, out, 1 << 20)
        else:
            out.write(blob)
    os.replace(tmp, path)
    print(f'[tickstore] boot-restore {day}: {path.stat().st_size} bytes from archive')


def _alive_path(ts_dir: str, day, scanner_id: str = '') -> Path:
    return Path(ts_dir) / 'alive' / f"{day}{('_' + scanner_id) if scanner_id else ''}"


def _alive_loop(ts_dir: str, day, scanner_id: str, every: float = 5.0) -> None:
    """Stamp "this scanner is alive" every few seconds. The tick log is shared by all scanner processes, so
    after a restart it cannot say when THIS one stopped; this stamp can. Best-effort: never raises."""
    path = _alive_path(ts_dir, day, scanner_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    tmp = path.with_name(path.name + '.tmp')
    while now_ist().date() == day:
        try:
            tmp.write_text(now_ist().isoformat())
            os.replace(tmp, path)
        except OSError:
            pass
        time.sleep(every)


def _last_alive(ts_dir: str, day, scanner_id: str = '', every: float = 5.0):
    """When this scanner was last known to be running today (its last stamp plus one interval), or None."""
    try:
        stamp = datetime.fromisoformat(_alive_path(ts_dir, day, scanner_id).read_text().strip())
    except (OSError, ValueError):
        return None
    return stamp + timedelta(seconds=every)


def _resume_marker(ts_dir: str, day, scanner_id: str = '') -> Path:
    return Path(ts_dir) / 'resume' / f"{day}{('_' + scanner_id) if scanner_id else ''}.state"


def _resume_or_fall_back(engine, smc_engine, journal, config: dict, scanner_id: str = '') -> tuple:
    """Resume today's session from the tick log + candle journal (radar/resume.py).

    Returns (0, when this scanner stopped) when the session was resumed. Otherwise the scanner is left
    exactly where the old code would have left it - the old restore has run on a clean engine - and
    (the number of candles IT restored, None) is returned, so the caller can do the SMC re-seeding that
    goes with the old restore.

    Four things send it to the old restore: no tick log for today (an ordinary morning start), no "alive"
    stamp for this scanner (without it the shared tick log cannot say when THIS scanner stopped), any
    exception, and an earlier attempt today that never finished. That last one matters because a resume
    that is killed (out of memory) or hangs raises nothing: without the marker, every restart would walk
    into the same wall."""
    from .resume import (_mark_gap_for_reconcile, load_event_history, make_guard, park_unreflected,
                         resume_session, smc_restore, smc_save)
    now = now_ist()
    tick_dir = os.environ.get('RADAR_TICKSTORE_DIR') or str(
        Path(__file__).resolve().parent.parent / 'data' / 'tickstore')
    marker = _resume_marker(tick_dir, engine.session, scanner_id)

    def old_restore(why: str) -> tuple:
        print(f'[resume] {why}')
        candles, _ = restore_today_from_local_logs(engine, journal)
        return candles, None

    try:
        _restore_tick_file_from_archive(tick_dir, engine.session)
    except Exception as e:
        print(f'[tickstore] boot-restore skipped (non-critical): {type(e).__name__}: {e}')
    tick_file = Path(tick_dir) / 'ticks' / f'{engine.session}.ndjson'
    try:
        has_ticks = tick_file.exists() and tick_file.stat().st_size > 0
        earlier = marker.read_text().strip() if marker.exists() else ''
    except OSError as e:
        return old_restore(f'cannot read the tick store ({e}); plain restart restore.')
    if not has_ticks:
        return old_restore('no tick log for today yet: a normal start (nothing to resume).')
    if earlier and not earlier.startswith('done'):
        return old_restore(f'an earlier resume today did not finish ({earlier[:60]}); plain restart restore.')
    alive = _last_alive(tick_dir, engine.session, scanner_id)
    if alive is None:
        return old_restore('no alive stamp for this scanner today; plain restart restore.')

    started = time.monotonic()
    baselines, health = dict(engine.baselines), engine.feed_health
    smc_saved = None
    try:
        # Budget (P2 hardening): a replay that runs too long or grows the process too much is abandoned for
        # the old restore - the scanner is offline while it runs, and the pod is shared by every scanner.
        guard = make_guard(float(os.environ.get('RADAR_RESUME_MAX_SECONDS') or 360),
                           float(os.environ.get('RADAR_RESUME_MAX_RSS_GROWTH_MB') or 450),
                           max_pod_fraction=float(os.environ.get('RADAR_RESUME_MAX_POD_MEMORY_FRACTION') or 0.85))
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f'started {now.isoformat()}')     # first: a kill from here on is never repeated today
        smc_saved = smc_save(smc_engine)      # a failed replay must not leave SMC half-replayed (see except)
        guard('after the SMC copy')           # the deep copy is the biggest single allocation: check it first
        write_health(scanner_id, ok=True, warmup={'phase': 'resuming'})
        history, started_today = load_event_history(engine, journal, now)
        # The replay gets a candle builder of its own: after real downtime its bar in progress has a hole
        # and its volume total is stale, so the live feed must not inherit it.
        # Ticks logged after this scanner stopped belong to another scanner process sharing the log.
        # Wired like the live builder (on_gap): a feed outage inside the replayed ticks hands its volume to
        # SMC's cumulative total exactly as it did live, so the resumed SMC RVOL matches the live one.
        replay_builder = LiveCandleBuilder(
            bar_minutes=engine.bar_minutes,
            on_gap=(smc_engine.add_unbarred_volume if smc_engine is not None else None))
        stats = resume_session(engine, smc_engine, journal, tick_dir, now,
                               replay_builder, config, after_crash=True,
                               ticks_until=min(now, alive), guard=guard)
        crash = datetime.fromisoformat(stats['last_tick']) if stats.get('last_tick') else None
        with engine.lock:
            engine.events = history[-150:]       # the signals as they were really announced
        parked = park_unreflected(engine, started_today)
        if parked:
            print(f'[resume] {len(parked)} stock(s) had a signal on record that the replay did not '
                  f'reconstruct - parked for the day: {", ".join(parked[:12])}')
        if crash is not None:
            # The replay itself took time: bars that closed while it ran (and the one open right now) are
            # gap bars too. Re-mark on the real clock.
            stats['gap_slots'] = stats.get('gap_slots', 0) + _mark_gap_for_reconcile(
                engine, crash, now_ist(), include_open=True)
        took = time.monotonic() - started
        ready = sum(1 for st in engine.states.values() if st.opening)
        marker.write_text(f'done {now.isoformat()} in {took:.0f}s')
        print(f"[resume] session resumed to its last tick ({str(stats.get('last_tick'))[11:19]}) in {took:.0f}s: "
              f"{stats['ticks']} ticks, {stats['official_ingested']} official candles ingested "
              f"(+{stats['official_stored']} stored), {stats['provisional_bars']} live bars, "
              f"{stats.get('gap_slots', 0)} gap bars left for reconciliation, "
              f"opening range ready for {ready}/{len(engine.states)}.")
        return 0, crash
    except Exception as e:
        try:
            marker.write_text(f'failed {now.isoformat()} {type(e).__name__}')
        except OSError:
            pass
        with engine.lock:
            engine.reset()
            engine.baselines = baselines
            engine.feed_health = health
        try:
            smc_restore(smc_engine, smc_saved)
        except Exception as e2:
            print(f'[resume] SMC state could not be put back ({type(e2).__name__}: {e2}); the old restore re-seeds it')
        journal.bar_ids.clear(); journal.anchor_ids.clear()
        for _m in ('bar_last', 'bar_revs'):
            if isinstance(getattr(journal, _m, None), dict):
                getattr(journal, _m).clear()
        return old_restore(f'FAILED ({type(e).__name__}: {e}); falling back to the plain restart restore.')


def merge_bars_into_smc(smc_engine, symbol: str, bars: list) -> int:
    """Give the SMC engine today's official candles it never saw (a late first start: SMC only gets live bars
    from the start on). Merged by bar time into what it already holds - the morning seed of earlier sessions
    and the live bars since the start - and re-analysed in time order (load_historical_candles), so nothing
    is fed twice and no bar is out of order. An official candle replaces a live copy of the same bar (the
    bar in progress at the start was only partly seen live). There is no tick replay: order blocks formed
    on these bars have their mitigation judged from the candles' highs and lows (LuxAlgo's rule: a block is
    dead once a later bar trades through its far edge; unless `smc_luxalgo_ob_freshness` is on, the legacy
    `update_order_block_mitigation` pass then also runs on the next tick), which approximates the intrabar
    touches a live engine would have seen. With `smc_incremental_structure` on, the merged list starts at the
    buffer's first candle, so the swing/internal structure state continues from its anchor
    (SMCEngine._seed_structure) rather than starting blind there.
    Returns the number of bars that were new to SMC."""
    st = smc_engine.states.get(symbol)
    if st is None or not bars:
        return 0
    with smc_engine.lock:                      # no live bar can slip in between the read and the reload
        by_ts = {int(c.at.timestamp()): c for c in st.candles}
        new = sum(1 for c in bars if int(c.at.timestamp()) not in by_ts)
        for c in bars:
            by_ts[int(c.at.timestamp())] = c
        smc_engine.load_historical_candles(symbol, [by_ts[k] for k in sorted(by_ts)])
    return new


class SmcCatchUp:
    """Re-pull TODAY's official candles into the SMC engine after a mid-session (re)start.

    SMC's cumulative RVOL is today's volume so far = the sum of today's bars (+ the volume a feed outage left in
    no bar, which the tick builder records - radar.aggregator; an outage needs no request). After a restart the
    bars before it are missing (the plain restore gives back only the candles the ORB journal had - for most
    stocks just the opening-range bar - and the downtime's bars are gone) and the bar in progress at the start is
    only partly seen. Before this the figure stayed understated for the rest of the day. Now each such stock is
    scheduled here and marked incomplete in the SMC engine (its cumulative RVOL shows None - never a low number);
    once the bar in progress at the start has closed, ONE history request (09:15 -> now) fetches today's
    official candles, every bar up to and including that one is merged into SMC (merge_bars_into_smc: an
    official candle replaces a live copy) and the mark is cleared.

    Request budget: served only when the reconcile loop has nothing of its own to fetch (opening-range anchors,
    fired signals, restart-gap rechecks and confirmed setups always go first). A transient failure re-queues the
    stock with a growing back-off; a rate limit / expired login / missing permission propagates to the loop,
    which halts the scan as for any history request. At most `max_per_symbol` requests per stock per DAY, counted
    in `state_path` so restarts cannot reset it: worst case max_per_symbol x stocks (3 x 100 = 300) a day. A stock
    that reaches the cap without success stays marked (RVOL None) for the day."""

    RETRY_SECONDS = 30

    def __init__(self, smc_engine, session: date, bar_minutes: int, grace_seconds: float = 12,
                 max_per_symbol: int = 3, state_path: Path | None = None):
        self.smc_engine = smc_engine
        self.session = session
        self.bar_delta = timedelta(minutes=bar_minutes)
        self.resolution = str(bar_minutes)
        self.grace = timedelta(seconds=float(grace_seconds))
        self.max_per_symbol = max_per_symbol
        self.state_path = Path(state_path) if state_path else None
        self.pending: dict = {}         # symbol -> latest bar start to merge (inclusive)
        self.not_before: dict = {}      # symbol -> earliest retry time after a failure
        self.fetches: dict = {}         # symbol -> history requests made today (all starts of the day)
        self.lock = threading.Lock()
        if self.state_path is not None:
            try:
                saved = json.loads(self.state_path.read_text(encoding='utf-8'))
                if saved.get('day') == session.isoformat():
                    self.fetches = {k: int(v) for k, v in (saved.get('fetches') or {}).items()}
            except (OSError, ValueError, TypeError, AttributeError):
                pass

    def _save(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix('.tmp')
            tmp.write_text(json.dumps({'day': self.session.isoformat(), 'fetches': self.fetches}), encoding='utf-8')
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def schedule(self, symbol: str, upto: datetime) -> bool:
        """Queue `symbol` (bars up to and including the one starting at `upto`) and mark its cumulative RVOL
        incomplete. False when the stock's request budget for the day is spent (it stays marked)."""
        if symbol not in self.smc_engine.states or upto.date() != self.session:
            return False
        self.smc_engine.mark_rvol_incomplete(symbol, True)
        with self.lock:
            if self.fetches.get(symbol, 0) >= self.max_per_symbol:
                return False
            cur = self.pending.get(symbol)
            self.pending[symbol] = upto if cur is None or upto > cur else cur
        return True

    def due(self, now: datetime) -> Optional[str]:
        """The stock whose catch-up is due (its last bar has closed, no back-off), oldest first; else None."""
        with self.lock:
            ready = [(t, s) for s, t in self.pending.items()
                     if t + self.bar_delta + self.grace <= now and self.not_before.get(s, now) <= now]
        return min(ready)[1] if ready else None

    def run_one(self, adapter, now: datetime) -> bool:
        """Serve one due stock (one history request). Returns True when a request was made. A rate limit / auth /
        permission error propagates (with the stock re-queued); any other failure re-queues it with back-off."""
        symbol = self.due(now)
        if symbol is None:
            return False
        with self.lock:
            upto = self.pending.pop(symbol)
            n = self.fetches[symbol] = self.fetches.get(symbol, 0) + 1
        self._save()
        start = market_dt(self.session, '09:15')
        try:
            candles = adapter.history(symbol, self.resolution, int(start.timestamp()),
                                      int((now - timedelta(seconds=60)).timestamp()))
        except (ApiRateLimitError, ApiAuthError, ApiPermissionError):
            with self.lock:
                self.pending.setdefault(symbol, upto)
            raise
        except Exception as e:
            with self.lock:
                if n < self.max_per_symbol:
                    self.pending.setdefault(symbol, upto)
                    self.not_before[symbol] = now + timedelta(seconds=self.RETRY_SECONDS * n)
            left = 'retrying' if n < self.max_per_symbol else 'request budget spent - its SMC RVOL stays blank today'
            print(f'[smc-catchup] {symbol}: {type(e).__name__}: {str(e)[:120]} ({left})')
            return True
        bars = [c for c in candles if c.at.date() == self.session and start <= c.at <= upto
                and c.at + self.bar_delta + self.grace <= now]
        if bars:
            merge_bars_into_smc(self.smc_engine, symbol, bars)
        self.smc_engine.clear_unbarred(symbol, upto)
        with self.lock:
            still = symbol in self.pending
            self.not_before.pop(symbol, None)
        if not still:
            self.smc_engine.mark_rvol_incomplete(symbol, False)
        return True


def smc_needs_catchup(smc_engine, symbol: str, started: datetime, bar_minutes: int) -> bool:
    """After a (re)start at `started`: does SMC lack any of today's volume up to the bar in progress? No when it
    already holds every bar from the open through the previous one (a resume replayed them) and the start came
    within 2 seconds of a bar boundary (the bar in progress is then seen whole); yes otherwise."""
    from .rvol import in_session
    st = smc_engine.states.get(symbol)
    if st is None:
        return False
    cur = bar_start(started, bar_minutes)
    if (started - cur).total_seconds() > 2:
        return True
    have = {c.at for c in st.candles if c.at.date() == started.date() and in_session(c.at)}
    t, step = market_dt(started.date(), '09:15'), timedelta(minutes=bar_minutes)
    while t < cur:
        if t not in have:
            return True
        t += step
    return False


def is_late_first_start(now: datetime, or_end: datetime, resume_crash, restored_candles: int,
                        ran_today: bool = False) -> bool:
    """True when the bars after the opening range must be caught up from official candles: this is the
    scanner's FIRST start of the day and it starts after the opening range ended. A normal pre-open start
    (09:08) or one inside the range needs nothing: every later bar is watched live.
    "First start" needs all of: P2 did not resume it, nothing of today was restored, AND no sign that this
    scanner ran earlier today (`ran_today`: its alive stamp or today's signals journal) - a mid-day restart
    whose candle journal was lost must not re-confirm breakouts or re-offer a retest from minutes ago."""
    return resume_crash is None and not restored_candles and not ran_today and now >= or_end


def _ran_earlier_today(journal, day, scanner_id: str) -> bool:
    """This scanner left a trace today before this start: an alive stamp, or rows in today's signals journal."""
    tick_dir = os.environ.get('RADAR_TICKSTORE_DIR') or str(Path(__file__).resolve().parent.parent / 'data' / 'tickstore')
    if _last_alive(tick_dir, day, scanner_id) is not None:
        return True
    try:
        with journal.events_path.open(encoding='utf-8') as fh:
            return sum(1 for line in fh if line.strip()) > 1      # more than the header
    except OSError:
        return False


def start_live(config: dict, selection_path: Path, port: int):
    # Selection already succeeded (it made FYERS calls), so the token is valid as the feed launches.
    # The web process reads this to show a real "live" vs a Reconnect CTA.
    _scanner_id = os.environ.get('RADAR_SCANNER_ID', '')
    write_health(_scanner_id, ok=True)
    p, info = read_selection(selection_path)
    today = now_ist().date()
    if p.get('for_session') != today.isoformat():
        raise ValueError('Selection is not for today. Run `python launch.py prepare` each trading morning.')
    from .utils import holiday, is_market_day
    if not is_market_day(today):
        h = holiday(today)
        raise ValueError(f'Market closed today ({h or "weekend"} in IST). Live scanning disabled.')
    journal = SessionJournal(today)
    _archive_selection(selection_path, today, _scanner_id)
    def on_signal(sig):
        journal.event(sig)                 # always persist to CSV
        try:
            from .notify import notify_signal
            notify_signal(sig, config)     # push actionable alerts to Telegram (no-op if unset)
        except Exception as e:             # a notifier failure must never break scanning
            print(f'Telegram notify failed: {type(e).__name__}: {e}')
    engine = RadarEngine(info, config, today, on_signal=on_signal)
    smc_engine = SMCEngine(info, config)  # SMC engine for Smart Money Concepts analysis
    smc_engine.session_clock = 'wall'     # a live scanner: "today" is the calendar session, never yesterday's bars

    # Let the ORB Level Engine fold the SMC engine's order blocks / FVGs into its confluence.
    def _smc_levels(symbol):
        s = smc_engine.states.get(symbol)
        if s is None:
            return [], []
        return list(s.order_blocks or []), list(s.fair_value_gaps or [])
    engine.smc_provider = _smc_levels
    # v2 P2 boot cutover (RADAR_REPLAY_RESTORE=1, OFF by default): instead of parking every stock that
    # already signalled, RESUME the session by re-running its ticks and official candles (radar/resume.py)
    # once warm-up is done, further down. Past the discovery cutoff the dashboard is review-only and the
    # old restore is what fills it, so that case is unchanged.
    _past_cutoff = now_ist() >= market_dt(today, config['new_signals_stop']) + timedelta(
        minutes=config['retest_expiry_minutes'])
    _resume = os.environ.get('RADAR_REPLAY_RESTORE') == '1' and not _past_cutoff
    restored_candles = restored_events = 0
    _restored_any = 0          # candles of today this scanner already had (0 = its first start of the day)
    if not _resume:
        restored_candles, restored_events = restore_today_from_local_logs(engine, journal)
        _restored_any = restored_candles
    if restored_candles or restored_events:
        print(f'Restored {restored_candles} prior completed candles and '
              f'{restored_events} historical events from local files. '
              'Historical events are NOT actionable.')

    # After the configured intraday discovery window, open a REVIEW-ONLY
    # dashboard without hitting FYERS or showing stale signals as tradeable.
    # Running at 14:00 with the default 11:30 cutoff must not silently look live.
    if now_ist() >= market_dt(today, config['new_signals_stop']) + timedelta(
            minutes=config['retest_expiry_minutes']):
        load_existing_baselines(engine, today)
        engine.update_health('SESSION CLOSED: new setups stop at '
                             f"{config['new_signals_stop']} IST; historical review only")
        for st in engine.states.values():
            st.state = 'SESSION_CLOSED'
            st.score = 0
            st.reason = ('Past the configured new-signals cutoff. No live scanning; '
                         'all historical alerts are for review only.')
        print('Today\'s discovery window has ended. Serving REVIEW-ONLY dashboard; '
              'no FYERS requests or live trading signals will be made.')
        from .dashboard import serve
        serve(engine, port=port, mode='REVIEW ONLY')
        return

    adapter = FyersAdapter(config)
    print(f'Loading cached prior-session {engine.bar_minutes}m volume baselines '
          '(warm up before 09:15 IST).')

    def _warm(done, total):
        write_health(_scanner_id, ok=True, warmup={'done': done, 'total': total, 'phase': 'baselines'})

    baselines = build_baselines(adapter, list(engine.states), today, config, on_progress=_warm)
    good = 0
    for symbol, values in baselines.items():
        if baseline_has_data(values, engine.rvol_cfg.mode):
            engine.set_baseline(symbol, values)
            good += 1
    if good < len(info) * 0.8:
        raise ValueError(f'Only {good}/{len(info)} RVOL baselines ready. '
                         'Insufficient history; refusing unreliable scans.')
    print(f'{good}/{len(info)} {engine.rvol_cfg.mode} RVOL baselines ready.')
    # SMC uses the SAME baseline (the last `rvol_length` regular sessions): its own seed is only a few sessions.
    for symbol, values in baselines.items():
        smc_engine.set_rvol_baseline(symbol, values)

    # Load the SMC seed: `smc_seed_days` (default 90 calendar days) of prior-session candles, so the structure,
    # its trailing extremes and ATR(200) equal the long chart's; streamed one symbol at a time from the cache
    print('Loading SMC historical context...')
    try:
        smc_loaded = load_smc_history(adapter, smc_engine, today, config)
        print(f'SMC engine initialized with history for {smc_loaded}/{len(info)} symbols')
    except Exception as e:
        print(f'SMC history loading failed (non-critical): {type(e).__name__}: {e}')
        print('SMC engine will build context from real-time data (slower to start)')

    # Restart-safe SMC RVOL: after a mid-session restart, fold today's RESTORED bars (ORB already
    # restored them into engine.states[*].completed from the local logs) into the SMC candle buffer, so
    # SMC cumulative RVOL reflects the full session instead of reading ~0. No-op on a clean morning start
    # (nothing restored). Guarded so it can never break warm-up.
    if restored_candles:
        try:
            _smc_seeded = seed_smc_with_restored_today(engine, smc_engine)
            print(f"Seeded SMC engine with today's restored bars for {_smc_seeded} symbols "
                  '(restart-safe RVOL).')
        except Exception as e:
            print(f'SMC restart-seed failed (non-critical): {type(e).__name__}: {e}')

    # Safety net: if any symbol is still below the 101-candle analysis gate (e.g. the cache load fell
    # through to a rate-limited live fetch on a mid-session restart), re-seed it from the on-disk cache
    # (API-free) + today's restored bars — otherwise the SMC radar silently empties. FAIL LOUD if it
    # can't recover, so an under-seeded engine is visible in health instead of looking like "no setups".
    try:
        _recovered, _still_short = topup_smc_seed(engine, smc_engine, today, config)
        if _still_short:
            msg = (f'SMC engine UNDER-SEEDED: {_still_short} symbol(s) below {SMC_MIN_CANDLES} candles '
                   'after warm-up + cache re-seed — their SMC radar rows will be empty until the live '
                   'feed fills them. Check the prior-session SMC cache / warm-up.')
            print('WARNING: ' + msg)
            try:
                write_health(_scanner_id, ok=True, warmup={'smc_under_seeded': _still_short,
                             'phase': 'smc-seed'})
            except Exception:
                pass
    except Exception as e:
        print(f'SMC top-up re-seed failed (non-critical): {type(e).__name__}: {e}')

    # Realtime path: aggregate websocket ticks into completed signal-interval candles and feed
    # them as PROVISIONAL bars (confirm ~1s after close). REST history reconciles each one.
    def on_bar_completed(sym, candle):
        engine.ingest_live_bar(sym, candle)   # Feed to ORB radar
        smc_engine.process_candle(sym, candle)  # Feed to SMC engine

    # SMC's bars of today must be whole for its cumulative RVOL. A feed outage needs no request: the builder hands
    # the volume it put in no bar to SMC (on_gap -> add_unbarred_volume). A mid-session start (below) schedules a
    # re-pull of today's official candles (SmcCatchUp).
    smc_catchup = SmcCatchUp(smc_engine, today, engine.bar_minutes,
                             grace_seconds=config.get('history_confirmation_grace_seconds', 12),
                             state_path=ROOT / 'data' / f"smc_catchup_{today.isoformat()}"
                                                       f"{('_' + _scanner_id) if _scanner_id else ''}.json")
    builder = LiveCandleBuilder(
        bar_minutes=engine.bar_minutes,
        on_bar=on_bar_completed,
        on_gap=smc_engine.add_unbarred_volume)      # a feed outage's volume: counted, never piled into a bar

    _resume_crash = None
    if _resume:
        _fell_back, _resume_crash = _resume_or_fall_back(engine, smc_engine, journal, config, _scanner_id)
        _restored_any = _fell_back
        if _fell_back:
            # The old restore ran after all, so do what goes with it (it was skipped above): fold today's
            # restored bars into the SMC engine, then re-check that every stock has enough history.
            try:
                seed_smc_with_restored_today(engine, smc_engine)
                topup_smc_seed(engine, smc_engine, today, config)
            except Exception as e:
                print(f'SMC restart-seed after fallback failed (non-critical): {type(e).__name__}: {e}')

    # v2 P1 (Scanner Architecture v2): optionally capture every raw tick to the append-only store.
    # NON-BLOCKING and best-effort — it can never stall or alter the live engine path. OFF by default
    # (RADAR_TICK_CAPTURE=1 to enable) until verified against a live session.
    _tick_log = None
    if os.environ.get('RADAR_TICK_CAPTURE') == '1':
        try:
            from .tickstore import TickLog
            _ts_dir = os.environ.get('RADAR_TICKSTORE_DIR') or str(
                Path(__file__).resolve().parent.parent / 'data' / 'tickstore')
            # Boot-restore (only when a durable archive is configured): the PVC normally persists the log
            # across restarts, but a node/AZ loss can take the RWO volume with it. If the local file is
            # gone but the archive has today's, recover it BEFORE the writer opens it so capture resumes
            # by appending. No-op when RADAR_TICKSTORE_PAR is unset (local/dev).
            try:
                _restore_tick_file_from_archive(_ts_dir, today)
            except Exception as e:
                print(f'[tickstore] boot-restore skipped (non-critical): {type(e).__name__}: {e}')
            _tick_log = TickLog(_ts_dir)
            print(f'[tickstore] tick capture ON -> {_ts_dir}')
        except Exception as e:
            print(f'[tickstore] capture init failed (non-critical): {type(e).__name__}: {e}')
            _tick_log = None
    # Buying / selling pressure for research, in its own small file; nothing in the platform reads it (radar/flow.py).
    _flow_log = None
    if _tick_log is not None and os.environ.get('RADAR_FLOW_CAPTURE', '1') == '1':
        try:
            from .flow import FlowRecorder
            _flow_log = FlowRecorder(_ts_dir, os.environ.get('RADAR_SCANNER_ID') or 'main')
            print('[flow] order-flow capture ON')
        except Exception as e:
            print(f'[flow] capture init failed (non-critical): {type(e).__name__}: {e}')

    def rollup_loop():
        # Durable OFF-NODE archive: ship the day's tick log to the object store periodically + once after
        # close, so backtests read it off-node (no kubectl-exec truncation) and it survives PVC/node loss.
        # Full-file idempotent overwrite; coarse interval since the file grows all day. Gated OFF by
        # default — only runs when RADAR_TICK_ROLLUP=1 or an OCI bucket is configured.
        from .tickstore import make_object_store
        try:
            store = make_object_store(_ts_dir)
        except Exception as e:
            print(f'[tickstore] archive store init failed (non-critical): {type(e).__name__}: {e}')
            return
        day = str(engine.session)
        every = max(60, int(os.environ.get('RADAR_TICK_ROLLUP_MINUTES') or 30) * 60)
        close_t = min(market_dt(engine.session, config.get('new_signals_stop', '15:00')) + timedelta(minutes=30),
                      market_dt(engine.session, '15:30'))
        done = False
        while now_ist().date() == engine.session and not done:
            # The last copy of the day at 15:32: the scanners are stopped at 15:40, before the next half-hour turn.
            left = (close_t + timedelta(minutes=2) - now_ist()).total_seconds()
            time.sleep(min(every, left) if left > 0 else 60)       # (past it: only after a failed copy, tried again)
            try:
                n = _tick_log.roll_up(day, store)
                print(f'[tickstore] archived {day}: {n} bytes')
                if now_ist() > close_t:
                    done = True
            except Exception as e:
                print(f'[tickstore] roll_up failed (non-critical): {type(e).__name__}: {e}')
            if _flow_log is not None:
                try:
                    if now_ist() > close_t:
                        _flow_log.flush(final=True)
                    print(f'[flow] archived {day}: {_flow_log.archive(day, store)} bytes, rows {_flow_log.rows}, '
                          f'dropped {_flow_log.dropped}, skipped {_flow_log.skipped}, errors {_flow_log.errors}')
                except Exception as e:
                    print(f'[flow] archive failed (non-critical): {type(e).__name__}: {e}')

    def on_tick(t):
        engine.update_tick(t)      # intrabar WATCH/READY/BREAKOUT_PENDING early warning
        smc_engine.process_tick(t.symbol, t)  # Update SMC with current price
        builder.add_tick(t)        # roll completed bars -> provisional confirmation
        if _tick_log is not None:
            _tick_log.append(t)    # v2 P1: best-effort, non-blocking capture (never blocks the feed)
        if _flow_log is not None:
            _flow_log.append(t)    # research only, last in line: queues and returns

    # FYERS WebSocket can run in a background SDK-owned thread.
    def run_socket():
        try:
            adapter.subscribe(list(engine.states), on_tick, engine.update_health)
        except Exception as e:
            engine.update_health(f'WebSocket failed: {type(e).__name__}: {e}')
            print(f'WebSocket failed: {type(e).__name__}: {e}')

    def flush_loop():
        # Finalize bars for thin/illiquid symbols that received no new-bar tick yet.
        grace = config.get('history_confirmation_grace_seconds', 12)
        while now_ist().date() == engine.session and not engine.halted:
            try:
                builder.flush_completed(now_ist(), grace_seconds=grace)  # on_bar ingests
            except Exception as e:
                engine.update_health(f'Live bar flush issue: {type(e).__name__}: {e}')
            time.sleep(1)

    write_health(_scanner_id, ok=True, warmup={'done': good, 'total': len(info), 'phase': 'connecting'})
    if _resume and _resume_crash is not None:
        try:      # the time between the resume and the feed starting is part of the gap as well
            from .resume import _mark_gap_for_reconcile
            _mark_gap_for_reconcile(engine, _resume_crash, now_ist(), include_open=True)
        except Exception as e:
            print(f'[resume] final gap marking skipped: {type(e).__name__}: {e}')
    _or_end = market_dt(today, config['open_range_start']) + timedelta(minutes=engine.or_minutes)
    if is_late_first_start(now_ist(), _or_end, _resume_crash, _restored_any,
                           ran_today=_ran_earlier_today(journal, today, _scanner_id)):
        # First start of the day, after the opening range (e.g. a late broker login): catch up the bars this
        # scanner never watched from their official candles instead of filing them unseen (engine docstring).
        _marked = engine.enable_late_start(now_ist())
        print(f"[late-start] first start of the day at {now_ist().strftime('%H:%M:%S')}, after the opening "
              f'range: bars since {_or_end.strftime("%H:%M")} are caught up from official candles as each '
              f'range is anchored ({_marked} marked now).')
    elif now_ist() >= market_dt(today, '09:15'):
        # A start after the open that is NOT a late first start (that one gives SMC its bars through the
        # late-start path): a restart (or a first start inside the opening range, whose bar in progress is
        # only partly seen live). SMC lacks the bars of the downtime and most of the morning - re-pull
        # today's official candles for every stock once the bar in progress now has closed.
        _started = now_ist()
        _upto = bar_start(_started, engine.bar_minutes)
        _n = sum(smc_catchup.schedule(_sym, _upto) for _sym in list(smc_engine.states)
                 if smc_needs_catchup(smc_engine, _sym, _started, engine.bar_minutes))
        print(f'[smc-catchup] mid-session start: today\'s candles up to {_upto.strftime("%H:%M")} will be '
              f're-pulled for {_n} SMC stocks when the loop is idle (cumulative RVOL needs every bar).')
    threading.Thread(target=run_socket, daemon=True, name='fyers-data-socket').start()
    threading.Thread(target=flush_loop, daemon=True, name='live-candle-flush').start()
    if _tick_log is not None:
        threading.Thread(target=_alive_loop, args=(_ts_dir, today, _scanner_id), daemon=True,
                         name='scanner-alive-stamp').start()
    def _late_bars_to_smc(sym, bars):
        try:
            merge_bars_into_smc(smc_engine, sym, bars)
        except Exception as e:                 # SMC is best-effort here; ORB's catch-up must not depend on it
            print(f'[late-start] SMC catch-up skipped for {sym}: {type(e).__name__}: {e}')

    def _official_bars_to_smc(sym, bars):
        try:
            smc_engine.reconcile_official(sym, bars)
        except Exception as e:                 # best-effort: ORB's reconciliation must not depend on it
            print(f'[reconcile] SMC official-candle correction skipped for {sym}: {type(e).__name__}: {e}')

    # smc_reconcile_official (default ON; audit S-B8): SMC's live bars are corrected to the official candles
    # whenever the reconcile loop fetches them (ORB's request budget - no extra FYERS calls).
    threading.Thread(target=reconcile_history, args=(adapter, engine, journal, _scanner_id, _late_bars_to_smc),
                     kwargs={'smc_catchup': smc_catchup,
                             'on_official_bars': (_official_bars_to_smc if config.get('smc_reconcile_official', True)
                                                  else None)},
                     daemon=True, name='history-candle-reconciliation').start()
    # Start the OCI archive daemon only when BOTH the switch is on AND a PAR is actually configured, so
    # the default-ON switch safely no-ops (no local-archive churn) until the terraform PAR secret lands.
    if (_tick_log is not None and os.environ.get('RADAR_TICK_ROLLUP') == '1'
            and os.environ.get('RADAR_TICKSTORE_PAR')):
        threading.Thread(target=rollup_loop, daemon=True, name='tick-rollup').start()
    from .dashboard import serve
    serve(engine, port=port, smc_engine=smc_engine)


def reconcile_history(adapter: FyersAdapter, engine: RadarEngine, journal: SessionJournal,
                      scanner_id: str = '', on_late_bars=None, smc_catchup: SmcCatchUp | None = None,
                      on_official_bars=None):
    """REST history verifies OR and full close; never confirms using incomplete websocket ticks.
    `smc_catchup`: today's candles re-pulled for SMC after a restart / feed outage, served between the
    loop's own requests (after a fired signal awaiting its official candle).
    `on_official_bars(symbol, bars)`: every official candle the loop fetches for its own reasons also corrects
    SMC's live-built copy (smc_reconcile_official; no extra request)."""
    checked = {}  # symbol -> most recent completed candle timestamp queried
    gap_retries = {}  # symbol -> extra fetches made for bars missed during a restart
    smc_late = {}     # late first start: symbol -> bar times before the start already given to SMC
    recheck = {}      # symbol -> monotonic time of its next extra fetch
    anchor_attempts = {}  # prevent one invalid symbol from starving the other 99
    failures_in_a_row = 0
    last_heartbeat = 0.0
    cfg = engine.config
    bar_minutes = engine.bar_minutes
    bar_delta = timedelta(minutes=bar_minutes)
    resolution = str(bar_minutes)
    start = market_dt(engine.session, '09:15')          # how far back each history call reaches
    # The opening-range window comes from config, not from `start`: on a special session (Muhurat)
    # the range opens in the afternoon while history is still fetched from 09:15.
    or_start = market_dt(engine.session, cfg['open_range_start'])
    or_end = or_start + timedelta(minutes=engine.or_minutes)
    # v2 P2: optional full-engine-state snapshot for the replay fidelity gate. OFF by default
    # (RADAR_STATE_SNAPSHOT=1). These MUST be defined here, in reconcile_history's own scope: the
    # scan loop runs in THIS function, not run_live. Referencing run_live's locals raised NameError
    # on the first iteration and killed the whole reconcile thread before any OR could anchor.
    _snap_on = os.environ.get('RADAR_STATE_SNAPSHOT') == '1'
    _snap_dir = os.environ.get('RADAR_TICKSTORE_DIR') or str(
        Path(__file__).resolve().parent.parent / 'data' / 'tickstore')
    _snap_every = int(os.environ.get('RADAR_STATE_SNAPSHOT_SECONDS') or 300)
    _snap_last = None
    if _snap_on:
        print(f'[snapshot] engine-state snapshot ON -> {_snap_dir} every {_snap_every}s')
    while True:
        now = now_ist()
        if _snap_on and (_snap_last is None or (now - _snap_last).total_seconds() >= _snap_every):
            try:
                from .snapshot import snapshot_engine, write_snapshot
                write_snapshot(_snap_dir, journal.day, now, snapshot_engine(engine, now), scanner_id)
                _snap_last = now
            except Exception as e:
                print(f'[snapshot] failed (non-critical): {type(e).__name__}: {e}')
        mono = time.monotonic()
        if mono - last_heartbeat >= 120:   # visibility: how fast are we spending the daily REST budget
            last_heartbeat = mono
            try:
                print(f'reconcile: FYERS history requests used today = {adapter.limit.daily}/'
                      f'{adapter.limit.per_day}')
            except Exception:
                pass
        if now.date() != engine.session:
            engine.update_health('Session finished; restart with today selection next trading day')
            return
        if now < market_dt(engine.session, '09:20') + timedelta(seconds=12):
            time.sleep(2)
            continue
        if now > market_dt(engine.session, cfg['new_signals_stop']) + timedelta(minutes=25):
            engine.update_health('Scanning completed for the day; audit after close')
            return
        # FYERS intraday history can include partial candles. Filter using completed candle time.
        if now.second < cfg['history_confirmation_grace_seconds'] and now.minute % bar_minutes == 0:
            time.sleep(0.6)
            continue
        latest_completed_start = bar_start(now, bar_minutes) - bar_delta
        target_epoch = int(latest_completed_start.timestamp())
        if target_epoch < int(start.timestamp()):
            time.sleep(1)
            continue
        with engine.lock:
            missing_anchors = [s for s, st in engine.states.items() if not st.opening]
        # Anchor first: all 100 symbols must have an authoritative ORH/ORL, even if no tick yet.
        # For near/pending/confirmed candidates, prioritize recent close checks afterwards.
        missing_anchors = [sym for sym in missing_anchors if
                           sym not in anchor_attempts or
                           (now - anchor_attempts[sym]).total_seconds() >= 80]
        # Default: reconcile only symbols with an actual fired provisional signal (or confirmed,
        # tracking) — not every symbol hovering near its OR boundary. This is what kept the daily
        # FYERS budget from lasting the full session. Set reconcile_signals_only=false to revert to
        # the wider near-boundary net.
        _verify = (engine.pending_reconcile if cfg.get('reconcile_signals_only', True)
                   else engine.needs_verification)
        active = [sym for sym in engine.states
                  if sym not in missing_anchors and _verify(sym)
                  and (checked.get(sym, 0) < target_epoch or recheck.get(sym, mono + 1) <= mono)]
        # A fired signal waiting for its official candle goes first; an extra look at a restart gap last.
        # Then stocks waiting for a retest (the only ones a trade can come from), then the rest.
        active.sort(key=lambda sym: (not engine.signal_pending(sym), engine.states[sym].state != 'CONFIRMED',
                                     recheck.get(sym, 0)))       # extra looks: oldest due first
        if engine.late_start_until is not None and any(s not in anchor_attempts for s in missing_anchors):
            # Late first start: every opening range gets its first fetch first (one fetch each also catches
            # most stocks up); extra looks at deferred gap bars wait, except for a fired signal awaiting its
            # official candle. Once every stock has had its first attempt this lifts - a stock that never
            # anchors must not hold everyone else's catch-up back every 80 seconds.
            active = [sym for sym in active if engine.signal_pending(sym)]
        # Unconfirmed ticks crossing/approaching boundary can enter the priority pool.
        queue = (active[:25] if active else []) + missing_anchors
        # Mark no candidate fetch outside the 25 per-cycle cap. This is an intentional free-API tradeoff.
        if not queue:
            # Idle: nothing of the loop's own is due. Only now may an SMC catch-up request go out, so it never
            # delays an anchor, a signal's official candle, a restart-gap recheck or a confirmed setup.
            due = smc_catchup.due(now) if smc_catchup is not None else None
            if due is None:
                time.sleep(1.5)
                continue
            queue = [None]
        symbol = queue[0]
        try:
            if symbol is None:
                smc_catchup.run_one(adapter, now)          # provider errors fall to the handler below
                failures_in_a_row = 0
                time.sleep(0.2)
                continue
            until = int((now - timedelta(seconds=60)).timestamp())
            candles = adapter.history(symbol, resolution, int(start.timestamp()), until)
            # Strictly discard unfinished bars, and avoid displaying late discovered historical
            # alerts as though real time. Only bootstrap OR bars when much later than closure.
            for bar in candles:
                if bar.at + bar_delta + timedelta(
                        seconds=cfg['history_confirmation_grace_seconds']) > now:
                    continue
                bar_ts = int(bar.at.timestamp())
                is_prov = engine.is_provisional(symbol, bar_ts)
                # Bars inside the opening-range window are always ingested, however late: they
                # build the range itself, and on 1m that is five bars rather than just the first.
                if (bar.at + bar_delta < now - timedelta(seconds=105)
                        and not (or_start <= bar.at < or_end) and not is_prov):
                    # Old bar never seen live: save for audit/continuity, but don't trigger
                    # late historical signals. (A provisional bar MUST still be reconciled.)
                    with engine.lock:
                        st = engine.states[symbol]
                        st.completed.setdefault(bar_ts, bar)
                    journal.candle(symbol, bar, now)
                    continue
                # Authoritative ingest: confirms live candidates and reconciles (validates
                # or retracts) any provisional signal built from this bar.
                engine.ingest_closed_bar(symbol, bar, observed_at=now)
                # On 1m the range is only complete after the last bar of the window, so record the
                # anchor the moment `opening` is actually set rather than on the first bar.
                if (or_start <= bar.at < or_end) and engine.states[symbol].opening:
                    journal.anchor(symbol, now)
                journal.candle(symbol, bar, now)
            # Every official candle fetched (no extra request) also corrects SMC's live-built copy of the bar.
            if on_official_bars is not None:
                _grace = timedelta(seconds=cfg['history_confirmation_grace_seconds'])
                closed = [b for b in candles if b.at + bar_delta + _grace <= now and b.at.date() == engine.session]
                if closed:
                    on_official_bars(symbol, closed)
            # Late first start: SMC never saw today's bars from before the start - give it the official ones,
            # once each, up to and including the bar in progress at the start (time-ordered merge).
            if on_late_bars is not None and engine.late_start_until is not None and engine.states[symbol].opening:
                last_slot = bar_start(engine.late_start_until, bar_minutes)
                done = smc_late.setdefault(symbol, set())
                due = [b for b in candles if b.at <= last_slot and int(b.at.timestamp()) not in done
                       and b.at + bar_delta + timedelta(seconds=cfg['history_confirmation_grace_seconds']) <= now
                       and b.at.date() == engine.session]
                if due:
                    on_late_bars(symbol, due)
                    done.update(int(b.at.timestamp()) for b in due)
            # Bars missed while the scanner was down (a resume marks them) may arrive before the stock's first
            # tick and be deferred: look again on the next pass rather than after the next bar - but only a
            # few times, so a stock that never ticks cannot eat the request budget.
            # Only a CLOSED gap bar counts (the bar still in progress has no official candle yet), and the
            # stock goes to the back of the queue for 10 seconds so the others are served first.
            checked[symbol] = target_epoch
            if engine.gap_pending(symbol, upto=target_epoch) and gap_retries.get(symbol, 0) < 6:
                gap_retries[symbol] = gap_retries.get(symbol, 0) + 1
                recheck[symbol] = time.monotonic() + 10
            else:
                recheck.pop(symbol, None)
            failures_in_a_row = 0
            if symbol in missing_anchors and not engine.states[symbol].opening:
                anchor_attempts[symbol] = now
        except (ApiRateLimitError, ApiAuthError, ApiPermissionError) as e:
            # NON-recoverable by retry — stop cleanly and tell the user what to do. (A restart won't
            # fix any of these: auth needs a fresh login, permission a broker-app change, rate-limit
            # a daily reset.) No CLI/dev hints; technical detail stays in the server log.
            rate_limited = isinstance(e, ApiRateLimitError)
            if isinstance(e, ApiAuthError):
                reason = ('Your broker session has expired. Log in to your broker for today to '
                          'resume the live scan.')
            elif isinstance(e, ApiPermissionError):
                reason = ('Your broker app is missing Market Data (quotes & history) permission. '
                          'Enable it in your broker app, then restart the scan.')
            else:  # rate_limited
                reason = ('Your broker hit its daily API limit (FYERS Standard allows 5,000 '
                          'requests/day). Live scanning pauses and resumes when the limit resets '
                          'next trading day. This is a broker limit, not a Rockstar Radar issue.')
            engine.halt(reason)
            write_health(scanner_id, ok=False, need_login=isinstance(e, ApiAuthError),
                         rate_limited=rate_limited, reason=reason)
            print('FATAL: FYERS data API unavailable; stopping live confirmation. '
                  'Do not trade from cached Radar statuses. ' + str(e)[:160])
            return
        except ApiError as e:
            # TRANSIENT (generic history error, provider outage, bad input): must NOT permanently kill
            # the feed — a brief blip at the open once took the scanner offline all day. Back off and
            # keep retrying; the loop resumes the instant FYERS recovers (failures reset on the next
            # success, above). The RateLimiter + escalating backoff keep this from becoming a request
            # storm (worst case ~1 req / 90s during a sustained outage).
            failures_in_a_row += 1
            backoff = min(5 * failures_in_a_row, 90)
            engine.update_health(f'Live data reconnecting — FYERS history error '
                                 f'(retry {failures_in_a_row}): {str(e)[:110]}')
            print(f'reconcile: history error #{failures_in_a_row}, backing off {backoff}s: {str(e)[:160]}')
            time.sleep(backoff)
        except Exception as e:
            engine.update_health(f'History reconcile issue: {type(e).__name__}: {e}')
            time.sleep(1)
        if time.monotonic() - last_heartbeat > 60:
            last_heartbeat = time.monotonic()
            snap = engine.snapshot()
            print(f'{snap["server_time_ist"]} OR ready={snap["anchors_ready"]}/{snap["monitored"]} '
                  f'candidates={snap["active_candidates"]}, events={len(engine.events)}')
        time.sleep(0.2)
