"""Realtime candle aggregation from FYERS SymbolUpdate ticks.

Phase 1 of the product roadmap: lets breakout confirmation fire ~1 second after a
bar closes, instead of waiting for the throttled REST-history sweep. Bar width comes
from the caller (see `signal_bar_minutes`), so the same builder serves both settings.

IMPORTANT — these are PROVISIONAL candles. A tick stream is LTP snapshots plus a
cumulative daily volume counter, not every executed trade. Open/high/low/close and
volume are therefore close estimates, never tick-exact. The authoritative FYERS
historical 5-minute candle must still reconcile every provisional bar (upgrade a
real breakout, or retract a local false positive). This module NEVER emits an
in-progress (unfinished) bar, mirroring the no-lookahead discipline of the engine.
"""
from __future__ import annotations
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional
from .models import Candle, Tick
from .utils import bar_start


@dataclass
class _Partial:
    """In-progress bar accumulator for one symbol."""
    start: datetime
    open: float
    high: float
    low: float
    close: float
    last_cum_vol: int            # cumulative vol_traded_today at the most recent tick
    close_time: datetime         # exchange time of the most recent tick in this bar


class LiveCandleBuilder:
    """Aggregates ticks into completed candles aligned to the exchange grid.

    Volume for a bar = (cumulative daily volume at bar end) - (cumulative at previous
    bar end). The first bar observed for a symbol can only measure the intra-bar delta
    (trades before its first tick are unknown), so it is an UNDERCOUNT, which fails
    closed (lower RVOL => fewer confirmations) and is corrected by REST reconciliation.

    A FEED OUTAGE - no tick from ANY symbol for FEED_GAP_SECONDS - that a symbol's silence
    spans across a bar boundary is treated the same way: the volume traded meanwhile
    belongs to the bars the outage covered, not to the first bar after it, so that bar
    counts only from its first tick (before this the outage's volume was piled into one
    bar: a spuriously high per-bar RVOL). The volume is not lost: `on_gap(symbol,
    bar_start, volume)` hands it over so the day's cumulative total stays exact (SMC:
    SMCEngine.add_unbarred_volume). A PARTIAL outage - one stock's ticks stop for at least
    one whole bar while the rest of the feed runs - is handled the same way when its day
    volume moved across the silence (trades happened that its feed did not show). A stock
    silent for less than a whole bar is not a gap. No request is made for either.

    A tick whose day volume is missing (0) never resets or lowers the running total: the
    last known day volume stands in for it.
    """

    FEED_GAP_SECONDS = 30

    def __init__(self, bar_minutes: int = 5,
                 on_bar: Optional[Callable[[str, Candle], None]] = None,
                 on_gap: Optional[Callable[[str, datetime, int], None]] = None):
        self.bar_minutes = bar_minutes
        self.on_bar = on_bar
        self.on_gap = on_gap
        self._partial: dict[str, _Partial] = {}
        # Cumulative daily volume at the close of the last EMITTED bar, per symbol.
        self._prev_cum: dict[str, int] = {}
        # Exchange time of each symbol's latest tick, of the latest tick of any symbol, and the recent feed
        # outages [(silent_from, silent_to)] - to recognise volume traded while the feed was down.
        self._last_tick: dict[str, datetime] = {}
        self._last_any: Optional[datetime] = None
        self._outages: list = []
        # symbol -> bar start whose gap could not be measured yet (its first tick carried no day volume)
        self._gap_pending: dict[str, datetime] = {}
        # Guards concurrent access: the websocket thread (add_tick) and the flush
        # thread (flush_completed) both mutate the dicts below. Lock order is always
        # builder -> engine (on_bar never calls back into the builder), so no deadlock.
        self._lock = threading.RLock()

    def _finalize(self, symbol: str, p: _Partial) -> Candle:
        baseline = self._prev_cum.get(symbol)
        if baseline is None:
            # First bar for this symbol: no prior cumulative reference available.
            baseline = p.last_cum_vol  # yields 0 volume unless more arrives; undercount.
        volume = max(0, int(p.last_cum_vol - baseline))
        self._prev_cum[symbol] = p.last_cum_vol
        candle = Candle(at=p.start, open=p.open, high=p.high,
                        low=p.low, close=p.close, volume=volume)
        if self.on_bar:
            self.on_bar(symbol, candle)
        return candle

    def add_tick(self, tick: Tick) -> Optional[Candle]:
        """Fold a tick into its bar. Returns a completed Candle when a tick from a
        later bar rolls the current one over, otherwise None."""
        if tick.price <= 0:
            return None
        bs = bar_start(tick.time, self.bar_minutes)
        gap = None
        with self._lock:
            cum = self._day_volume(tick)
            if self._last_any is not None and (tick.time - self._last_any).total_seconds() > self.FEED_GAP_SECONDS:
                self._outages = self._outages[-50:] + [(self._last_any, tick.time)]
            if self._last_any is None or tick.time > self._last_any:
                self._last_any = tick.time
            p = self._partial.get(tick.symbol)
            if p is None:
                gap = self._gap_before(tick, bs)
                self._prev_cum.setdefault(tick.symbol, cum)
                self._partial[tick.symbol] = _Partial(
                    start=bs, open=tick.price, high=tick.price, low=tick.price,
                    close=tick.price, last_cum_vol=cum,
                    close_time=tick.time)
                completed = None
            elif bs < p.start:
                # Backdated / out-of-order tick: ignore for bar building.
                return None
            elif bs == p.start:
                self._last_tick[tick.symbol] = max(tick.time, self._last_tick.get(tick.symbol, tick.time))
                if self._gap_pending.get(tick.symbol) == bs and int(tick.daily_volume or 0) > 0:
                    # The gap's first tick had no day volume: measure it on the first tick that has one.
                    del self._gap_pending[tick.symbol]
                    gap = self._take_gap(tick, bs)
                p.high = max(p.high, tick.price)
                p.low = min(p.low, tick.price)
                p.close = tick.price
                p.last_cum_vol = max(p.last_cum_vol, cum)
                p.close_time = max(p.close_time, tick.time)
                completed = None
            else:
                # bs > p.start: the current bar is complete; emit it, then open the new one.
                completed = self._finalize(tick.symbol, p)
                gap = self._gap_before(tick, bs)
                self._partial[tick.symbol] = _Partial(
                    start=bs, open=tick.price, high=tick.price, low=tick.price,
                    close=tick.price, last_cum_vol=cum,
                    close_time=tick.time)
        if gap is not None and self.on_gap:
            try:
                self.on_gap(tick.symbol, *gap)
            except Exception:
                pass                     # the receiver must never break bar building
        return completed

    def _day_volume(self, tick: Tick) -> int:
        """(Caller holds the lock.) The tick's day volume, never below the last known one for the symbol (a tick
        with the field missing or 0 must not reset the running total - the next bar would count the whole day)."""
        known = self._prev_cum.get(tick.symbol, 0) or 0
        p = self._partial.get(tick.symbol)
        if p is not None:
            known = max(known, p.last_cum_vol)
        return max(int(tick.daily_volume or 0), known)

    def _gap_before(self, tick: Tick, bs: datetime):
        """(Caller holds the lock; `tick` opens the bar starting at `bs`.) When the volume since this symbol's
        previous tick was (at least partly) traded unseen - a feed outage spans the silence, or the symbol's own
        ticks stopped for at least one whole bar while its day volume moved (a partial outage) - start this bar's volume at this tick and return (bs, that volume) for the day's total;
        else None. Silence before the open (pre-open -> 09:15) is not a gap. A first tick without a day volume
        defers the measurement to the bar's first tick that has one."""
        self._gap_pending.pop(tick.symbol, None)
        prev = self._last_tick.get(tick.symbol)
        self._last_tick[tick.symbol] = tick.time
        if prev is None or prev.date() != bs.date() or prev >= bs or prev.hour * 60 + prev.minute < 9 * 60 + 15:
            return None
        feed_down = any(prev <= a and b <= tick.time for a, b in self._outages)
        # One stock silent for at least one whole bar (a slow stock's ordinary minutes-long pause is not a gap: its
        # next trade then belongs in the bar it happens in).
        silent = bs > bar_start(prev, self.bar_minutes) + timedelta(minutes=self.bar_minutes)
        if not (feed_down or silent):
            return None
        if int(tick.daily_volume or 0) <= 0:
            self._gap_pending[tick.symbol] = bs
            return None
        return self._take_gap(tick, bs)

    def _take_gap(self, tick: Tick, bs: datetime):
        """(Caller holds the lock.) Move the day volume traded since the last emitted bar's end out of the bar at
        `bs` (it starts at this tick) and return (bs, moved) - or None when nothing traded meanwhile."""
        before = self._prev_cum.get(tick.symbol)
        if before is None:
            return None
        moved = int(tick.daily_volume) - int(before)
        if moved <= 0:
            return None
        self._prev_cum[tick.symbol] = int(tick.daily_volume)
        return (bs, moved)

    def flush_completed(self, now: datetime, grace_seconds: float = 2.0) -> list[tuple[str, Candle]]:
        """Finalize any in-progress bar whose window has already elapsed,
        even if no new-bar tick has arrived yet (thin/illiquid symbols). Keeps the
        feed realtime without fabricating empty bars for symbols with no ticks."""
        emitted: list[tuple[str, Candle]] = []
        cutoff = now - timedelta(seconds=grace_seconds)
        with self._lock:
            for symbol, p in list(self._partial.items()):
                if p.start + timedelta(minutes=self.bar_minutes) <= cutoff:
                    emitted.append((symbol, self._finalize(symbol, p)))
                    del self._partial[symbol]
        return emitted

    def seed_prev_cumulative(self, symbol: str, cumulative_volume: int) -> None:
        """Optional: seed the volume baseline from an authoritative source (e.g. the
        last REST candle) so the first live bar measures a correct volume delta."""
        with self._lock:
            self._prev_cum[symbol] = int(cumulative_volume)
