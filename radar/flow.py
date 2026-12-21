"""Order-flow recorder: buying and selling pressure, saved for research (2026-12-21).

The FYERS feed sends, with every price, how many shares are waiting to be bought and sold; the scanner only used the
price. Each stock's ticks are summed into 10-second rows in the scanner's OWN small file (`<root>/flow/<day>_<id>.ndjson`),
separate from the tick log that restarts are rebuilt from. Nothing in the platform reads it: no signal, order or screen
depends on it, and no failure here may ever reach the live feed.

One row: s symbol, t bucket start (epoch), n ticks, p last price, v day volume, b/k best bid/ask, bs/as shares at them,
tb/ts total shares waiting to be bought/sold, ib/it average imbalance (-1 all sellers .. +1 all buyers) at the best price
and in total, il/ih its lowest and highest at the best price, qn how many ticks carried those quantities (0: unknown, not
balanced), sp average ask-bid gap, bv/sv volume traded by buyers/sellers (at the ask/bid just before the trade, else by the
price change), tn updates in which shares traded, mq the largest of them, lq size of the last trade, g seconds since the
stock's previous tick when over 10 (that row's volume then covers the gap too), f=1 the first row after a (re)start: volume
traded before it is in v only. The off-site copies of one day overlap after a restart: drop identical rows. Pre-open and post-close ticks are recorded too: filter by time."""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from pathlib import Path

from .models import Tick

BUCKET = 10
AHEAD_SECONDS = 120      # a tick stamped further ahead of the clock than this is wrong


class FlowRecorder:
    def __init__(self, root: str | Path, name: str = '', *, max_queue: int = 50_000, clock=time.time):
        self.dir = Path(root) / 'flow'
        self.dir.mkdir(parents=True, exist_ok=True)
        self.name = ''.join(c for c in str(name) if c.isalnum() or c in '-_') or 'main'
        self.dropped = self.errors = self.rows = self.skipped = 0
        self._clock = clock
        self._started = time.strftime('%H%M%S')
        for old in self.dir.glob(f'*_{self.name}.ndjson.*.gz.tmp'):     # left by a scanner killed while compressing
            old.unlink(missing_ok=True)
        self._q: queue.Queue = queue.Queue(maxsize=max_queue)
        self._last: dict = {}                            # symbol -> its previous tick
        self._open: dict = {}                            # symbol -> the row being summed
        self._out: dict = {}                             # day -> finished lines not written yet
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name='flowlog', daemon=True)
        self._thread.start()

    def path_for(self, day: str) -> Path:
        return self.dir / f'{day}_{self.name}.ndjson'

    def append(self, tick: Tick) -> None:
        """Called on the live feed's thread: only queues, never waits, never raises."""
        try:
            self._q.put_nowait(tick)
        except queue.Full:
            self.dropped += 1

    # ---- writer thread
    def _add(self, t: Tick) -> None:
        sec = int(t.time.timestamp())
        start = sec - sec % BUCKET
        prev, seen = self._last.get(t.symbol) or (None, 0)
        volume = int(t.daily_volume or 0)
        if sec > self._clock() + AHEAD_SECONDS or (prev is not None and t.time < prev.time):
            self.skipped += 1                            # a wrong clock, or a late tick
            return
        if prev is not None and not volume and t.time.date() == prev.time.date():
            volume = seen                                # this update came without the day's volume
        if prev is not None and volume < seen:
            if t.time == prev.time:
                self.skipped += 1                        # two updates of one second, out of order
                return
            # A new day - or the previous volume was wrong: start again from this one, never wait for the old figure.
            self.skipped += t.time.date() == prev.time.date()
            prev, seen = None, 0
        row = self._open.get(t.symbol)
        if row is not None and row['t'] != start:
            self._finish(row)
            row = None
        if row is None:
            row = self._open[t.symbol] = {'s': t.symbol, 't': start, 'n': 0, 'ib': 0.0, 'it': 0.0, 'bv': 0, 'sv': 0,
                                          'qn': 0, 'sp': 0.0, 'tn': 0, 'mq': 0, '_t': 0, '_s': 0,
                                          'day': t.time.date().isoformat()}
        self._last[t.symbol] = (t, volume)
        row['n'] += 1
        if prev is None:
            row['f'] = 1
        else:
            gap = sec - int(prev.time.timestamp())
            if gap > BUCKET:
                row['g'] = max(gap, row.get('g', 0))
            traded = volume - seen
            if traded > 0 and seen:
                row['tn'] += 1
                row['mq'] = max(row['mq'], traded)
                if prev.ask_price and t.price >= prev.ask_price:
                    side = 'bv'
                elif prev.bid_price and t.price <= prev.bid_price:
                    side = 'sv'
                else:
                    side = 'bv' if t.price > prev.price else 'sv' if t.price < prev.price else None
                if side:
                    row[side] += traded
                else:                                    # no telling: half each
                    row['bv'] += traded // 2
                    row['sv'] += traded - traded // 2
        if t.bid_size or t.ask_size:
            now = (t.bid_size - t.ask_size) / (t.bid_size + t.ask_size)
            row['qn'] += 1
            row['ib'] += now
            row['il'], row['ih'] = round(min(now, row.get('il', 1)), 3), round(max(now, row.get('ih', -1)), 3)
        if t.total_buy_qty or t.total_sell_qty:
            row['_t'] += 1
            row['it'] += (t.total_buy_qty - t.total_sell_qty) / (t.total_buy_qty + t.total_sell_qty)
        if t.bid_price and t.ask_price:
            row['_s'] += 1
            row['sp'] += t.ask_price - t.bid_price
        row.update(p=t.price, v=volume, b=t.bid_price, k=t.ask_price, bs=t.bid_size, ts=t.total_sell_qty,
                   tb=t.total_buy_qty, lq=t.last_qty)
        row['as'] = t.ask_size

    def _finish(self, row: dict) -> None:
        day, nt, ns = row.pop('day'), row.pop('_t'), row.pop('_s')
        for key, n, digits in (('ib', row['qn'], 3), ('it', nt, 3), ('sp', ns, 4)):
            row[key] = round(row[key] / n, digits) if n else None
        self._out.setdefault(day, []).append(json.dumps(row, separators=(',', ':')) + '\n')

    def _write(self) -> None:
        for day in list(self._out):
            lines = self._out.pop(day)
            try:
                with open(self.path_for(day), 'a', encoding='utf-8') as f:
                    f.write(''.join(lines))
                self.rows += len(lines)
            except OSError:
                self.errors += 1                         # disk trouble: these rows are lost, the feed is not affected

    def _drain(self) -> None:
        while True:
            try:
                tick = self._q.get_nowait()
            except queue.Empty:
                return
            try:
                self._add(tick)
            except Exception:
                self.errors += 1

    def _run(self) -> None:
        while not self._stop.wait(2.0):
            try:
                with self._lock:
                    self._drain()
                    self._write()
            except Exception:
                self.errors += 1

    def flush(self, final: bool = False) -> None:
        """Write what is finished; `final` also closes the rows still being summed (the end of the day)."""
        with self._lock:
            self._drain()
            if final:
                for sym in list(self._open):
                    self._finish(self._open.pop(sym))
            self._write()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self.flush(final=True)

    def archive(self, day: str, store) -> int:
        """Compress the day's file and copy it to the off-site store. Returns the bytes sent."""
        import gzip
        import shutil
        self.flush()
        path = self.path_for(day)
        if not path.exists():
            return 0
        tmp = path.with_name(f'{path.name}.{os.getpid()}.gz.tmp')
        try:
            with open(path, 'rb') as src, gzip.open(tmp, 'wb') as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            # Named by this process's start: a restart on an empty volume can never overwrite the morning's copy.
            store.put_file(f'flow/{day}_{self.name}_{self._started}.ndjson.gz', tmp)
            return tmp.stat().st_size
        finally:
            tmp.unlink(missing_ok=True)
