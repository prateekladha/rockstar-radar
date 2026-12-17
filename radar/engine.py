"""Deterministic five-minute opening-range radar.

No order placement. Live alerts are only hypotheses; execution requires manual checking.
"""
from __future__ import annotations
import statistics
import threading
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import Callable
from . import levels as level_engine
from .models import Candle, Instrument, Signal, SymbolState, Tick
from .risk import position_size
from .rvol import RvolConfig, baseline_has_data, rvol_runtime, rvol_thresholds
from .utils import IST, bar_start, market_dt, now_ist, signal_bar_minutes


SIGNAL_STATES = {'WATCH', 'READY', 'BREAKOUT_PENDING', 'CONFIRMED',
                 'RETEST_CANDIDATE', 'RETEST_READY', 'RISK_FAIL', 'FAILED',
                 'EXPIRED', 'RETRACTED'}
PERSISTENT_STATES = {'CONFIRMED', 'RETEST_CANDIDATE', 'RETEST_READY',
                     'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED', 'SESSION_CONSUMED'}


def same_time_baseline(history: list[Candle], cutoff: date, lookback_sessions: int = 20):
    """Median volume of the same clock slot on previous sessions.

    Slot width is whatever the supplied history uses, so feeding 1-minute candles yields a
    1-minute baseline. RVOL is then a ratio of like for like and stays comparable across both
    settings — a 1-minute bar is measured against 1-minute norms, not against a 5-minute one.
    """
    days = sorted({c.at.date() for c in history if c.at.date() < cutoff})[-lookback_sessions:]
    included = set(days)
    volumes = defaultdict(list)
    for c in history:
        if c.at.date() in included and c.volume > 0 and c.at.hour in range(9, 16):
            volumes[c.at.strftime('%H:%M')].append(c.volume)
    # Only use sufficiently populated history; don't fake normal volumes when missing.
    return {key: statistics.median(v) for key, v in volumes.items()
            if len(v) >= min(8, len(days)) and len(days) >= 10}


class RadarEngine:
    def __init__(self, instruments: list[Instrument], config: dict,
                 session: date, mode: str = 'LIVE', on_signal: Callable[[Signal], None] | None = None):
        self.config = config
        self.mode = mode
        self.session = session
        # Candle the state machine evaluates. The opening range is a fixed wall-clock window
        # (09:15-09:20) and keeps its own width; `bar_minutes` only sets how finely the session is
        # watched afterwards, so on 1m the OR is assembled from five bars instead of being one.
        self.bar_minutes = signal_bar_minutes(config)
        self.bar_seconds = self.bar_minutes * 60
        self.bar_delta = timedelta(minutes=self.bar_minutes)
        self.or_minutes = max(1, int(config.get('open_range_minutes', 5) or 5))
        self.or_bar_count = max(1, self.or_minutes // self.bar_minutes)
        self.lock = threading.RLock()
        self.states = {info.symbol: SymbolState(info) for info in instruments}
        # Optional hook: returns (order_blocks, fair_value_gaps) for a symbol, so the Level Engine can
        # fold the SMC engine's blocks/gaps into ORB confluence. Set by the service that owns both
        # engines; left None when ORB runs standalone. Kept as a callback to avoid a hard SMC dependency.
        self.smc_provider: Callable[[str], tuple] | None = None
        # ONE RVOL metric for the whole product, driven by the user's settings (radar.rvol).
        # `baselines` now holds the richer {'bar':…, 'cum':…} dict build_baseline() produces, so
        # either mode can be evaluated per bar. Gate thresholds are per-mode so switching the metric
        # keeps the WATCH/READY/confirm gates calibrated to whatever scale is active.
        # ORB uses PER-BAR RVOL (a breakout bar's volume conviction) — config `orb_rvol_mode`, falling back
        # to the shared `rvol_mode`. (SMC uses cumulative, set independently in its own engine.)
        self.rvol_cfg = RvolConfig.from_config(config, mode=config.get('orb_rvol_mode'))
        self.rvol_th = rvol_thresholds(config, self.rvol_cfg.mode)
        self.baselines: dict[str, dict] = {}
        self.events: list[Signal] = []
        self.on_signal = on_signal
        self.feed_health = 'DISCONNECTED' if mode == 'LIVE' else 'SIMULATED'
        self.halted = False
        self.notes: list[str] = []
        # Late first start of the day (radar/service.start_live): the scanner began after the opening range,
        # e.g. because the broker login came late. Until this moment no bar after the range was watched, so
        # those bars are caught up from the official candles - see `enable_late_start`.
        self.late_start_until: datetime | None = None
        # How often each gap bar's official candle has been deferred for want of a live tick (see
        # _judge_gap_without_ticks).
        self._gap_defers: dict = {}

    def reset(self):
        """Re-initialize all symbol states for a fresh session (the simulation loop replays)."""
        with self.lock:
            self.states = {sym: SymbolState(st.info) for sym, st in self.states.items()}
            self.events = []
            self.halted = False
            self.feed_health = 'SIMULATED'
            self._gap_defers = {}

    def set_baseline(self, symbol: str, values: dict[str, float]):
        with self.lock:
            if symbol in self.states:
                self.baselines[symbol] = values

    def update_health(self, health: str):
        with self.lock:
            if self.halted:
                return
            self.feed_health = health[:250]
            self.notes = ([f'{now_ist().strftime("%H:%M:%S")} {health[:160]}'] + self.notes)[:15]

    def halt(self, reason: str):
        """Fail closed: suppress all active trading signals after an upstream block."""
        with self.lock:
            self.halted = True
            self.feed_health = ('HALTED — ' + reason)[:250]
            self.notes = ([f'{now_ist().strftime("%H:%M:%S")} {self.feed_health[:160]}']
                          + self.notes)[:15]
            for st in self.states.values():
                st.state = 'HALTED'
                st.score = 0
                st.reason = 'FYERS data unavailable; no actionable signals'

    def _event(self, st: SymbolState, new_state: str, when: datetime,
               note: str, level: float, provisional: bool = False):
        # Dedup transitions; no repeated noisy WATCH events every tick.
        # Provisional and authoritative share a key so a later authoritative bar
        # does not re-emit an already-delivered signal; upgrades update reason in place
        # and retractions emit a distinct RETRACTED state (its own key) so the user
        # is told to stand down.
        key = f'{when.date()}:{st.side}:{new_state}'
        if key == st.last_event_key:
            return
        st.last_event_key = key
        st.last_signal_time = when
        # REAL wall clock - not now_ist(), which is the accelerated clock inside a practice simulation:
        # this is only ever compared with real-clock database times (when an alert was sent).
        st.state_changed_at = datetime.now(IST)
        actual = now_ist() if self.mode == 'LIVE' else when
        lag_sec = max(0.0, (actual - when).total_seconds())
        sig = Signal(time=when.astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'),
                     symbol=st.info.symbol, side=st.side, state=new_state,
                     score=st.score, price=round(st.last_tick.price if st.last_tick else 0, 2),
                     rvol=round(st.rvol, 2) if st.rvol is not None else None,
                     note=note, level=round(level, 2),
                     entry=st.entry, stop=st.stop, target=st.target,
                     net_rr=round(st.net_rr, 2) if st.net_rr is not None else None,
                     delivered_time_ist=actual.astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'),
                     detection_lag_seconds=round(lag_sec, 1), provisional=provisional)
        self.events.append(sig)
        if self.on_signal:
            self.on_signal(sig)

    def update_tick(self, t: Tick, received_at: datetime | None = None):
        """Early warning can be intrabar; never mark breakout confirmed from a tick."""
        with self.lock:
            if self.halted:
                return
            st = self.states.get(t.symbol)
            if st is None or t.price <= 0 or t.time.date() != self.session:
                return
            current_time = (received_at or now_ist()).astimezone(IST)
            # Backdated/out-of-order ticks and stale feed cannot trigger live alerts.
            if self.mode == 'LIVE' and (abs((current_time - t.time).total_seconds()) >
                                         self.config['market_feed_stale_seconds']):
                st.stale = True
                return
            if st.last_tick and t.time < st.last_tick.time:
                return
            st.last_tick = t
            st.stale = False
            if not st.opening:
                st.state = 'WAIT_OR'
                return
            if not (market_dt(self.session, self.config['watch_start']) <= t.time <=
                    market_dt(self.session, self.config['new_signals_stop'])):
                return
            if st.confirmed_at or st.state in PERSISTENT_STATES:
                return
            op = st.opening
            width = (op.high - op.low) / op.open * 100
            if not (self.config['min_open_range_width_pct'] <= width <=
                    self.config['max_open_range_width_pct']):
                st.state, st.reason = 'FILTERED', 'Opening range too narrow/wide'
                return
            # After laptop sleep/restart the newest stored bar may be hours old.
            # Suppress WATCH/READY until a recent authoritative completed bar exists.
            # An unfinished websocket tick is not a substitute for volume history.
            last = max(st.completed.values(), key=lambda x: x.at)
            if (self.mode == 'LIVE' and
                (current_time - (last.at + self.bar_delta)).total_seconds() > 600):
                st.state, st.reason, st.score = (
                    'RECOVERING',
                    f'Waiting for recent completed {self.bar_minutes}-minute candle after restart', 0)
                return
            st.rvol = self._rvol(st, last)
            st.vwap = t.avg_trade_price or self._candle_vwap(st)
            if st.rvol is None or st.vwap is None:
                st.state, st.reason = 'WAIT_VOLUME', 'Insufficient baseline / VWAP data'
                return
            lo_dist = (t.price - op.low) / op.low * 100
            hi_dist = (op.high - t.price) / op.high * 100
            options = [('LONG', hi_dist, op.high, t.price >= st.vwap),
                       ('SHORT', lo_dist, op.low, t.price <= st.vwap)]
            # Only candidates approaching/outside OR boundary by a controlled amount.
            options = [x for x in options if -self.config['max_extension_pct'] <= x[1] <=
                       self.config['near_boundary_pct'] and x[3]]
            if not options or st.rvol < self.rvol_th['watch']:
                st.state, st.reason, st.score = 'NONE', 'No active qualifying approach', 0
                return
            side, distance, level, _ = min(options, key=lambda x: abs(x[1]))
            st.side, st.distance_pct = side, round(distance, 3)
            st.score = self._score(st, distance)
            if distance < 0:
                next_state = 'BREAKOUT_PENDING'
                st.reason = f'Intrabar breach; wait for complete {self.bar_minutes}-minute close'
            elif distance <= self.config['ready_boundary_pct'] and st.rvol >= self.rvol_th['ready']:
                next_state = 'READY'
                st.reason = 'Near OR boundary; VWAP aligned and volume improving'
            else:
                next_state = 'WATCH'
                st.reason = 'Approaching OR boundary; breakout not yet confirmed'
            if next_state != st.state:
                st.state = next_state
                self._event(st, next_state, t.time, st.reason, level)

    def _rvol(self, st: SymbolState, candle: Candle):
        """RVOL for this bar in the user's configured mode (radar.rvol — one metric product-wide).

        per_bar uses this bar's volume vs the same-slot prior-session median; cumulative uses
        today's cumulative in-session volume up to this bar vs the prior-session cumulative mean at
        the same slot. today_cum is summed from today's completed bars (plus this candle).
        """
        baseline = self.baselines.get(st.info.symbol)
        if not baseline:
            return None
        today = {c.at: c for c in st.completed.values()
                 if c.at.date() == candle.at.date() and c.at.hour in range(9, 16)
                 and c.at <= candle.at}
        today[candle.at] = candle
        today_cum = sum((c.volume or 0.0) for c in today.values())
        return rvol_runtime(self.rvol_cfg, baseline, slot=candle.at.strftime('%H:%M'),
                            bar_volume=(candle.volume or 0.0), today_cum=today_cum)

    @staticmethod
    def _candle_vwap(st: SymbolState, upto: datetime | None = None):
        # OHLC typical-price approximation; price is approximate, not quote-level true VWAP.
        # `upto`: the VWAP as it stood when that bar closed (bars after it are left out).
        bars = sorted((c for c in st.completed.values() if upto is None or c.at <= upto), key=lambda x: x.at)
        denominator = sum(c.volume for c in bars)
        return (sum(((c.high + c.low + c.close) / 3) * c.volume for c in bars)
                / denominator) if denominator else None

    def _score(self, st: SymbolState, distance: float) -> int:
        cfg = self.config
        proximity = max(0, 30 * (1 - max(0.0, distance) / cfg['near_boundary_pct']))
        # Volume term, normalised to the ACTIVE RVOL metric's confirm threshold so the 0-30 points mean
        # the same thing in either mode. (The old hardcoded /1.5 + cap 3.0 was the per-bar confirm scale;
        # on the now-default cumulative metric — which sits ~1.0-1.3, not 1.5-3.0 — it scored volume
        # ~2-3x too low and under-ranked genuinely heavy stocks.) confirm points → 14, 2x → the 30 cap;
        # for per_bar (confirm 1.5) this is identical to the previous formula.
        _cfm = self.rvol_th.get('confirm') or 1.5
        volume = min(30, 14 * min(st.rvol or 0, 2 * _cfm) / _cfm)
        liquidity = min(20, st.info.median_turnover_cr / 100 * 20)
        momentum = 12 if (st.last_tick and st.vwap and
                          ((st.last_tick.price >= st.vwap) == (st.side == 'LONG'))) else 0
        width = (8 if st.opening and 0.25 <=
                 (st.opening.high - st.opening.low) / st.opening.open * 100 <= 1.8 else 2)
        return int(min(100, round(proximity + volume + liquidity + momentum + width)))

    def _in_or_window(self, candle: Candle) -> bool:
        start = market_dt(self.session, self.config['open_range_start'])
        return start <= candle.at < start + timedelta(minutes=self.or_minutes)

    def _build_opening(self, st: SymbolState) -> Candle | None:
        """Merge the opening-range bars into the one candle the rules are written against.

        Returns None until every bar of the window has arrived. A range built from four of five
        minutes can understate the high or the low, and those two numbers set every breakout,
        retest and stop for the rest of the day — so an incomplete range yields no signals at all,
        which is the safe way to be wrong.
        """
        if len(st.or_bars) < self.or_bar_count:
            return None
        bars = [st.or_bars[k] for k in sorted(st.or_bars)]
        return Candle(at=bars[0].at, open=bars[0].open,
                      high=max(b.high for b in bars), low=min(b.low for b in bars),
                      close=bars[-1].close, volume=sum(b.volume for b in bars))

    def ingest_live_bar(self, symbol: str, candle: Candle,
                        observed_at: datetime | None = None):
        """Feed a websocket-aggregated 5m candle as a PROVISIONAL bar (realtime path).

        Provisional confirmations/retests fire ~1s after a bar closes and are later
        reconciled (validated or retracted) by the authoritative FYERS history bar.
        """
        self.ingest_closed_bar(symbol, candle, observed_at=observed_at, provisional=True)

    def is_provisional(self, symbol: str, ts: int) -> bool:
        with self.lock:
            st = self.states.get(symbol)
            return bool(st and ts in st.provisional_ts)

    def _confirm_test(self, st: SymbolState, prev, candle: Candle):
        """Pure breakout gate, shared by live confirmation and REST reconciliation.

        Returns (side, level, extension, ok, reason). side/level/extension are set
        whenever a boundary close occurred (even if a later gate fails); ok is True
        only when every gate passes. side is None when no boundary close happened.
        """
        op = st.opening
        width = (op.high - op.low) / op.open * 100
        if not (self.config['min_open_range_width_pct'] <= width <=
                self.config['max_open_range_width_pct']):
            return None, None, None, False, 'Opening range width out of configured range'
        if prev is None:
            return (None, None, None, False,
                    f'Missing previous {self.bar_minutes}-minute candle; cannot confirm breakout')
        for side, passed, level, extension in (
            ('LONG', prev.close <= op.high and candle.close > op.high,
             op.high, (candle.close - op.high) / op.high * 100),
            ('SHORT', prev.close >= op.low and candle.close < op.low,
             op.low, (op.low - candle.close) / op.low * 100)
        ):
            if not passed:
                continue
            if extension > self.config['max_extension_pct']:
                return side, level, extension, False, 'Breakout closed too far beyond OR boundary (extended)'
            if not st.rvol or st.rvol < self.rvol_th['confirm']:
                return side, level, extension, False, 'Breakout closed with insufficient historical RVOL'
            if candle.close * candle.volume / 1e7 < self._min_bar_turnover_cr():
                return (side, level, extension, False,
                        f'Insufficient {self.bar_minutes}-minute traded value')
            if st.vwap is None or ((side == 'LONG') != (candle.close > st.vwap)):
                return (side, level, extension, False,
                        f'Breakout not aligned with {self.bar_minutes}-minute OHLC-derived VWAP proxy')
            return (side, level, extension, True,
                    f'Completed {self.bar_minutes}m close beyond OR + RVOL + VWAP; waiting for retest')
        return None, None, None, False, 'No completed close beyond opening range'

    def _min_bar_turnover_cr(self) -> float:
        """Per-bar traded-value floor, scaled to the bar being measured.

        `min_bar_turnover_cr` is calibrated against a 5-minute bar. A 1-minute bar carries roughly
        a fifth of the turnover, so applying the raw figure would reject nearly every breakout and
        the 1-minute setting would look broken rather than merely stricter.
        """
        return self.config['min_bar_turnover_cr'] * self.bar_minutes / 5

    def _breakout_levels(self, st: SymbolState, op, entry: float, side: str,
                         ref_low: float, ref_high: float):
        """Stop / nearest prior-session target / net-R:R for an entry at `entry`. Shared by the retest
        entry and the aggressive CONFIRMED (breakout) entry so both price the trade identically.
        `ref_low`/`ref_high` are the signal candle's wick (the retest candle, or the confirming candle
        for a breakout entry).

        Stop placement (orb_stop_mode):
          'atr_floor': stop beyond the OR level and the signal wick, WIDENED to at least atr_mult ×
              daily ATR so it isn't a sub-0.2% hair-trigger noise takes out. Risk = max(structure
              distance, atr_mult × ATR). On a nearby target the wide risk can drop net R:R under the
              gate (setup then hidden / not entered).
          'structure': stop at the structural level only (just beyond the OR level / wick), no ATR
              widening — the way a discretionary trader places it. Tighter risk, better R:R, more
              exposed to noise. ATR is still the fallback when there's no structural level.
        The struct buffer (orb_struct_buffer_pct, default 0.10%) is how far beyond the OR level the
        stop sits; the wick buffer tracks at half of it, preserving the original 2:1 ratio."""
        atr_mult = self.config.get('intraday_atr_stop_mult', 0.5)
        stop_mode = self.config.get('orb_stop_mode', 'atr_floor')
        struct_buf = (self.config.get('orb_struct_buffer_pct', 0.10) or 0.10) / 100.0
        wick_buf = struct_buf / 2.0
        atr_dist = entry * (st.info.daily_atr_pct or 0) / 100 * atr_mult
        if side == 'LONG':
            struct_stop = min(op.high * (1 - struct_buf), ref_low * (1 - wick_buf))
            stop = struct_stop if stop_mode == 'structure' else (
                min(struct_stop, entry - atr_dist) if atr_dist else struct_stop)
            targets = sorted(x for x in st.info.resistance if x > entry * 1.001)
        else:
            struct_stop = max(op.low * (1 + struct_buf), ref_high * (1 + wick_buf))
            stop = struct_stop if stop_mode == 'structure' else (
                max(struct_stop, entry + atr_dist) if atr_dist else struct_stop)
            targets = sorted((x for x in st.info.support if x < entry * 0.999), reverse=True)
        # Minimum stop-distance floor: a sub-0.4% structure stop is a hair-trigger that noise/slippage
        # takes out live, and the tiny risk over-sizes the position (e.g. ANGELONE 0.23% -> qty 2207).
        # Floor the risk at the larger of a % of price and a fraction of DAILY ATR, in any stop mode.
        min_dist = max(entry * (self.config.get('orb_min_stop_pct', 0.4) or 0) / 100.0,
                       entry * (st.info.daily_atr_pct or 0) / 100.0
                       * (self.config.get('orb_min_stop_atr_mult', 0.5) or 0))
        if min_dist > 0:
            stop = (entry - min_dist) if (side == 'LONG' and stop > entry - min_dist) else \
                   (entry + min_dist) if (side == 'SHORT' and stop < entry + min_dist) else stop
        # Sweep-aware stop (orb_stop_beyond_liquidity): widen the stop BEYOND the OPPOSITE OR boundary —
        # the obvious liquidity shelf where the crowd's breakout stops sit — so a sweep of the range that
        # then reverses doesn't stop us out. Wider risk => lower R:R / fewer trades: a deliberate trade-off,
        # default OFF. rr (below) recomputes against the widened stop.
        if bool(self.config.get('orb_stop_beyond_liquidity', False)):
            liq = op.low * (1 - wick_buf) if side == 'LONG' else op.high * (1 + wick_buf)
            stop = min(stop, liq) if side == 'LONG' else max(stop, liq)
        target = targets[0] if targets else None
        rr = None
        if target:
            cost = entry * self.config['estimated_roundtrip_cost_pct'] / 100
            reward = ((target - entry) if side == 'LONG' else (entry - target)) - cost
            risk = abs(entry - stop) + cost
            if risk > 0:
                rr = reward / risk
        return stop, target, rr

    def _level_plan(self, st: SymbolState, op, entry: float, side: str):
        """Build a Level-Engine trade plan from the full ORB confluence pool: intraday completed
        candles (→ EMA / volume profile / EQH-EQL), Fib pivots (prior-day OHLC), the opening range,
        prior-session S/R, and the SMC engine's order blocks / FVGs (via `smc_provider`). Returns None
        when no valid confluence trade exists."""
        candles = [st.completed[k] for k in sorted(st.completed)]
        if not candles:
            return None
        info = st.info
        prev_day = None
        if info.previous_high and info.previous_low and info.previous_close:
            prev_day = {'high': info.previous_high, 'low': info.previous_low,
                        'close': info.previous_close}
        obs, fvgs = [], []
        if self.smc_provider:
            try:
                obs, fvgs = self.smc_provider(info.symbol)
            except Exception:
                obs, fvgs = [], []
        extra = level_engine.prior_session_levels(info.resistance, info.support, self.config)
        return level_engine.build_trade_plan(
            direction=side, price=entry, candles=candles, config=self.config,
            or_high=op.high, or_low=op.low, prev_day=prev_day,
            mtf=level_engine.mtf_from_instrument(info),
            order_blocks=obs, fvgs=fvgs, extra_levels=extra)

    def _attach_breakout_ticket(self, st: SymbolState, side: str, candle: Candle):
        """Price the breakout (CONFIRMED) entry itself and attach it to the state, so auto-trade with
        trigger=CONFIRMED can enter on the breakout instead of only on a later retest. Entry is the
        confirming close; stop/target/net-R:R come from the shared pricing. Gated by the SAME net-R:R
        floor as the retest: if the breakout entry doesn't clear it (or there's no prior-session
        target), the ticket is left UNSET and the signal simply waits for a tighter-risk retest entry
        — exactly the pre-fix behaviour for those breakouts. Idempotent: safe to re-run when an
        authoritative bar validates a provisional confirmation (re-prices off the authoritative bar)."""
        op = st.opening
        if op is None:
            st.entry = st.stop = st.target = st.net_rr = None
            return
        entry = candle.close
        stop, target, rr = self._breakout_levels(st, op, entry, side, candle.low, candle.high)
        if rr is not None and rr >= self.config['min_net_reward_risk']:
            st.entry, st.stop, st.target, st.net_rr = entry, stop, target, rr
        else:
            st.entry = st.stop = st.target = st.net_rr = None

    def _apply_confirmation(self, st: SymbolState, side: str, level: float,
                            candle: Candle, ts: int, provisional: bool):
        st.state, st.confirmed_side = 'CONFIRMED', side
        st.confirmed_at = candle.at + self.bar_delta
        st.confirmed_low, st.confirmed_high = candle.low, candle.high
        st.confirm_bar_ts = ts
        st.confirm_provisional = provisional
        st.retest_withdrawn = False
        st.score = max(st.score, 65)
        st.reason = (('PROVISIONAL (live) — ' if provisional else '') +
                     f'Completed {self.bar_minutes}m close beyond OR + RVOL + VWAP; '
                     'waiting for retest')
        # Attach a breakout-entry ticket so trigger=CONFIRMED can enter on the breakout itself (was a
        # no-op before: CONFIRMED carried no entry/stop and the order engine skipped it). Gated by the
        # same net-R:R floor; set BEFORE the event so the CONFIRMED signal is recorded with its ticket.
        self._attach_breakout_ticket(st, side, candle)
        self._event(st, 'CONFIRMED', st.confirmed_at, st.reason, level, provisional=provisional)

    def _retract(self, st: SymbolState, candle: Candle, reason: str):
        """Stand down: an authoritative bar did not confirm a live-provisional signal."""
        level = (st.opening.high if st.confirmed_side == 'LONG' else st.opening.low) if st.opening else 0
        st.side = st.confirmed_side or st.side
        st.state = 'RETRACTED'
        st.score = 0
        st.reason = reason
        st.confirmed_at = None
        st.confirmed_side = ''
        st.confirm_provisional = False
        st.retest_provisional = False
        st.entry = st.stop = st.target = st.net_rr = None
        self._event(st, 'RETRACTED', candle.at + self.bar_delta, reason, level or 0)

    def _withdraw_retest(self, st: SymbolState, candle: Candle, announce: bool = True):
        """The authoritative bar shows a live-provisional retest was NOT a retest. The setup is still alive
        (breakout confirmed, waiting for a real retest), so this is not a RETRACTED:
          - the ticket is blanked: the provisional retest's levels are void, and the breakout's own entry
            belonged to the breakout bar's close, long past - a row whose retest was just withdrawn offers
            nothing until a real retest prices a new ticket;
          - the signal clock goes back to the breakout, so nothing looks freshly signalled;
          - the event de-dup is re-armed, so the NEXT real retest is announced (it shares the withdrawn
            one's key and would otherwise be dropped silently);
          - the user, who was alerted to the provisional retest, is told it was withdrawn."""
        st.entry = st.stop = st.target = st.net_rr = None
        st.retest_bar_ts = 0
        st.retest_withdrawn = True
        st.reason = 'Provisional retest not confirmed by authoritative data; still waiting for a retest'
        st.score = min(st.score, st.pre_retest_score or 65)   # back to the breakout's score, not the retest's 80
        when = candle.at + self.bar_delta
        st.last_event_key = f'{when.date()}:{st.side}:CONFIRMED'
        st.last_signal_time = st.confirmed_at
        st.state_changed_at = datetime.now(IST)
        if not announce:                               # nothing was announced, so nothing to take back
            return
        actual = now_ist() if self.mode == 'LIVE' else when
        sig = Signal(time=when.astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'),
                     symbol=st.info.symbol, side=st.side, state='RETEST_WITHDRAWN',
                     score=st.score, price=round(st.last_tick.price if st.last_tick else 0, 2),
                     rvol=round(st.rvol, 2) if st.rvol is not None else None,
                     note=st.reason, level=round((st.opening.high if st.side == 'LONG' else st.opening.low)
                                                 if st.opening else 0, 2),
                     entry=None, stop=None, target=None, net_rr=None,
                     delivered_time_ist=actual.astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'),
                     detection_lag_seconds=round(max(0.0, (actual - when).total_seconds()), 1), provisional=False)
        self.events.append(sig)
        if self.on_signal:
            self.on_signal(sig)

    def _reconcile(self, st: SymbolState, candle: Candle, ts: int, prev, wall: datetime):
        """Authoritative candle replacing a provisional bar: validate or retract."""
        # The symbol's RVOL is that of its latest bar (a breakout bar being validated below is judged on its
        # own figures, computed there).
        # A late authoritative copy of an OLD bar must not overwrite it (the radar would show the 09:25
        # bar's RVOL on a breakout that happened at 11:35).
        if ts >= max(st.completed, default=ts):
            st.rvol = self._rvol(st, candle)
        st.vwap = self._candle_vwap(st)
        if ts == st.confirm_bar_ts and st.confirm_provisional:
            # Judge the breakout bar against the RVOL and VWAP of ITS OWN moment. REST can deliver this
            # copy long after the bar closed; the day's VWAP has moved since (it rises behind a breakout
            # that worked), and measured against today's VWAP a perfectly good breakout looked "not
            # aligned" and was retracted.
            shown = (st.rvol, st.vwap)
            st.rvol, st.vwap = self._rvol(st, candle), self._candle_vwap(st, upto=candle.at)
            side, level, extension, ok, reason = self._confirm_test(st, prev, candle)
            if ts < max(st.completed, default=ts):         # not the latest bar: the row keeps its current figures
                st.rvol, st.vwap = shown
            if ok and side == st.confirmed_side:
                st.confirm_provisional = False
                # Re-price the breakout ticket off the authoritative bar: only now (non-provisional)
                # will trigger=CONFIRMED actually enter, so the entry/stop must reflect real data.
                # Only while still waiting for the retest: REST can lag the live stream, and if the
                # retest has already happened its ticket must not be replaced by the breakout's.
                if st.state == 'CONFIRMED' and not st.retest_withdrawn:
                    st.reason = (f'Breakout validated by authoritative FYERS {self.bar_minutes}m '
                                 'candle; waiting for retest')
                    self._attach_breakout_ticket(st, st.confirmed_side, candle)
                return
            self._retract(st, candle,
                          'Provisional breakout not confirmed by authoritative data: ' + reason)
            return
        if ts in st.gap_ts and not st.confirmed_at:
            # A bar from the restart gap, for a stock that has not broken out: its first delivery came
            # before the stock had ticked again and was deferred. Give it the breakout test the normal
            # path would have given it, on the figures of its own moment.
            st.gap_ts.discard(ts)
            if not (market_dt(self.session, self.config['watch_start']) <= candle.at <
                    market_dt(self.session, self.config['new_signals_stop'])):
                return                                   # outside the signal window, as on the normal path
            if prev is None or st.state in ('RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED',
                                            'SESSION_CONSUMED'):
                return
            shown = (st.rvol, st.vwap)
            st.rvol, st.vwap = self._rvol(st, candle), self._candle_vwap(st, upto=candle.at)
            side, level, extension, ok, reason = self._confirm_test(st, prev, candle)
            if ts < max(st.completed, default=ts):
                st.rvol, st.vwap = shown
            if side is not None:
                st.side = side
                st.distance_pct = -round(extension, 3)
                st.reason = reason
                if ok:
                    self._apply_confirmation(st, side, level, candle, ts, False)
            return
        if ts == st.retest_bar_ts and st.retest_provisional and st.confirmed_at:
            # Re-run the retest on the authoritative bar; it may validate or overturn it.
            was_ready = st.state == 'RETEST_READY'          # a provisional retest the user may have been sent
            # the live bar produced a verdict (announced, rejected on reward:risk, failed or expired)
            had_verdict = st.state in ('RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED')
            st.state = 'CONFIRMED'
            st.retest_provisional = False
            # Only a retest that was already TRADEABLE live is exempt from the lateness rule (its official
            # copy merely validates it). Anything else that a late official copy would turn INTO a tradeable
            # retest - a live "not a retest", a live RISK_FAIL, a live FAILED - is a first sighting.
            self._evaluate_retest(st, candle, wall, provisional=False, first_seen=not was_ready)
            if st.state == 'CONFIRMED' and had_verdict:
                # The live bar produced a verdict and the authoritative bar says it was not a retest at all:
                # the row goes back to plain "waiting for a retest" (levels, reason, clock, score and event
                # de-dup all reset). Only an ANNOUNCED retest is announced as withdrawn. An ordinary bar that
                # neither copy called a retest - the normal case, on every bar after a breakout - falls
                # through and changes nothing.
                self._withdraw_retest(st, candle, announce=was_ready)
            elif was_ready and st.state in ('FAILED', 'EXPIRED'):
                # Overturned outright: the provisional retest's levels must not stay on a dead row.
                st.entry = st.stop = st.target = st.net_rr = None
            return
        if st.confirmed_at and st.state == 'RETEST_READY':
            # Only bars AFTER the retest can invalidate it. A late authoritative copy of an older bar
            # (REST lagging the live stream) says nothing about what price did since.
            if st.retest_bar_ts is not None and ts > st.retest_bar_ts:
                self._check_retest_runaway(st, candle)       # invalidate a RETEST_READY that ran past entry
                if st.state == 'RETEST_READY':               # still ready? check the opposite failure
                    self._check_retest_reversal(st, candle)  # ...reversed back past its own stop (breakout failed)
        elif st.confirmed_at and st.state not in (
                'RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED'):
            self._evaluate_retest(st, candle, wall, provisional=False)

    def ingest_closed_bar(self, symbol: str, candle: Candle,
                          observed_at: datetime | None = None, provisional: bool = False):
        """Ingest a COMPLETED 5m candle.

        provisional=False: authoritative FYERS history candle — the source of truth.
        provisional=True: live candle aggregated from the websocket tick stream, used
        to confirm breakouts ~1s after bar close; always reconciled later. The opening
        range is NEVER anchored from a provisional bar.
        """
        with self.lock:
            if self.halted:
                return
            st = self.states.get(symbol)
            if st is None or candle.at.date() != self.session:
                return
            wall = observed_at or now_ist()
            if candle.at + self.bar_delta > wall:
                # Explicit guard against future/partially completed candles.
                return
            # Session candle window — config-driven so non-standard sessions work (e.g. the practice
            # simulation can run an evening window). Defaults to the normal NSE day.
            _sess_open = self.config.get('session_open') or self.config.get('open_range_start') or '09:15'
            _sess_close = self.config.get('session_close') or '15:30'
            if not (market_dt(self.session, _sess_open) <= candle.at < market_dt(self.session, _sess_close)):
                return
            ts = int(candle.at.timestamp())
            is_or = self._in_or_window(candle)
            if is_or and provisional:
                return  # opening range must be authoritative; wait for REST history
            existing = ts in st.completed
            if existing and not (ts in st.provisional_ts and not provisional):
                # Already stored, and this is not an authoritative reconciliation.
                return
            # If bar feed is discontinuous, don't silently confirm a transition.
            prev = st.completed.get(ts - self.bar_seconds)
            st.completed[ts] = candle
            if provisional:
                st.provisional_ts.add(ts)
            else:
                st.provisional_ts.discard(ts)
                if st.gap_ts:
                    # Official candles arrive oldest first. A restart-gap slot OLDER than this bar that
                    # still has no candle is never going to get one (nothing traded): stop waiting for it.
                    for g in [g for g in st.gap_ts if g < ts and g not in st.completed]:
                        st.gap_ts.discard(g)
                        st.provisional_ts.discard(g)
            if is_or:
                st.or_bars[ts] = candle
                opening = self._build_opening(st)
                if opening is None:
                    st.state = 'WAIT_OR'
                    st.reason = (f'Opening range forming: {len(st.or_bars)}/{self.or_bar_count} '
                                 f'{self.bar_minutes}m bars of {self.or_minutes}m window received')
                    return
                st.opening = opening
                st.state = 'NO_SETUP'
                st.reason = (f'Opening range finalized from {self.or_bar_count} authoritative '
                             f'{self.bar_minutes}m candle(s)')
                self._mark_late_gap(st)          # late first start: the bars after the range are caught up
                return
            if st.opening is None:
                return
            # Authoritative bar replacing a provisional one -> reconcile and stop.
            if not provisional and existing:
                if self.mode == 'LIVE' and (st.last_tick is None or
                        (wall - st.last_tick.time).total_seconds() >
                        self.config['market_feed_stale_seconds']):
                    if not self._judge_gap_without_ticks(st, ts, provisional):
                        st.reason = 'FYERS market feed stale; defer reconciliation'
                        # DEFER, not drop: keep the bar marked as awaiting reconciliation, or the next delivery
                        # of this same bar is ignored as "already stored" and its provisional signal is never
                        # validated (and REST keeps re-fetching the symbol for the rest of the day).
                        st.provisional_ts.add(ts)
                        return
                    self._reconcile(st, candle, ts, prev, wall)
                    self._no_price_no_trade(st, candle)
                    return
                self._reconcile(st, candle, ts, prev, wall)
                return
            if st.state in ('RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED',
                            'RETRACTED', 'SESSION_CONSUMED'):
                return
            if not (market_dt(self.session, self.config['watch_start']) <= candle.at <
                    market_dt(self.session, self.config['new_signals_stop'])):
                # A confirmed breakout just before the cutoff may retest shortly after.
                if not (st.confirmed_at is not None and
                        candle.at < market_dt(self.session, self.config['new_signals_stop']) +
                        timedelta(minutes=self.config['retest_expiry_minutes'])):
                    return
            st.rvol = self._rvol(st, candle)
            st.vwap = self._candle_vwap(st)
            if st.confirmed_at:
                if self.mode == 'LIVE' and (st.last_tick is None or
                        (wall - st.last_tick.time).total_seconds() >
                        self.config['market_feed_stale_seconds']):
                    if not self._judge_gap_without_ticks(st, ts, provisional):
                        st.reason = 'FYERS market feed stale; refuse retest evaluation'
                        if not provisional and ts in st.gap_ts:
                            # A bar from the restart gap, delivered before this stock's first tick since the
                            # restart. DEFER, not drop: keep it marked so its next delivery is evaluated -
                            # otherwise a breakout that failed during the downtime would be forgotten.
                            st.provisional_ts.add(ts)
                        return
                    self._evaluate_retest(st, candle, wall, provisional=False)
                    self._no_price_no_trade(st, candle)
                    return
                if provisional and st.gap_ts and any(g < ts and g in st.provisional_ts for g in st.gap_ts):
                    # Bars from the restart gap are still waiting for their official candles. They come
                    # first: a live bar must not be read as the retest of a breakout that may already have
                    # failed while the process was down. This bar's own official copy re-runs the test.
                    st.reason = 'Waiting for the restart gap to be reconciled before judging a retest'
                    return
                self._evaluate_retest(st, candle, wall, provisional=provisional)
                return
            if prev is None:
                st.reason = (f'Missing previous {self.bar_minutes}-minute candle; '
                             'cannot confirm breakout')
                return
            if provisional and st.gap_ts and any(g < ts and g in st.provisional_ts for g in st.gap_ts):
                # Bars from the restart/late-start gap are still waiting to be judged: they come first. A live bar
                # must not confirm a breakout when an earlier gap bar may show the setup already failed. This
                # bar's own official copy re-runs the test once the gap is reconciled.
                st.reason = 'Waiting for the start-up gap to be reconciled before judging a breakout'
                return
            if self.mode == 'LIVE' and (st.last_tick is None or
                    (wall - st.last_tick.time).total_seconds() >
                    self.config['market_feed_stale_seconds']):
                if not self._judge_gap_without_ticks(st, ts, provisional):
                    st.reason = 'FYERS market feed stale; refuse new confirmation'
                    if not provisional and ts in st.gap_ts:
                        # A bar from the restart gap, delivered before this stock's first tick since the
                        # restart: keep it marked so its next delivery is judged (defer, not drop).
                        st.provisional_ts.add(ts)
                    return
            side, level, extension, ok, reason = self._confirm_test(st, prev, candle)
            if side is None:
                return  # no boundary close (or width out of range): unchanged, as before
            st.side = side
            st.distance_pct = -round(extension, 3)
            st.reason = reason
            if not ok:
                return
            self._apply_confirmation(st, side, level, candle, ts, provisional)

    def _check_retest_runaway(self, st: SymbolState, candle: Candle):
        """Invalidate a RETEST_READY whose price has run too far PAST the entry to still be a clean retest
        fill. RETEST_READY is otherwise persistent (never re-evaluated), so a signal that broke out and ran
        away keeps showing as tradeable and the auto-trader would chase a limit that no longer fills. When
        the latest close is more than `retest_runaway_pct` beyond the entry (in the trade direction), mark
        it EXPIRED. 0 disables. Gates the SIGNAL only; open positions are unaffected."""
        runaway = float(self.config.get('retest_runaway_pct', 0) or 0)
        if runaway <= 0 or not st.entry or not st.confirmed_side:
            return
        beyond = ((candle.close - st.entry) / st.entry * 100) if st.confirmed_side == 'LONG' \
            else ((st.entry - candle.close) / st.entry * 100)
        if beyond > runaway:
            st.reason = f'Price ran {beyond:.2f}% past the retest entry — no longer a clean entry'
            st.state = 'EXPIRED'
            st.retest_provisional = False
            self._event(st, 'EXPIRED', candle.at + self.bar_delta, st.reason, st.entry)
            st.entry = st.stop = st.target = st.net_rr = None   # a dead row offers no levels

    def _check_retest_reversal(self, st: SymbolState, candle: Candle):
        """Invalidate a RETEST_READY whose price has REVERSED back past its own stop — the breakout failed
        AFTER the signal became retest-ready, so the setup is dead (any entry would already be stopped out).
        The mirror of `_check_retest_runaway` (price running too far the OTHER way). Without this, a standing
        RETEST_READY (a persistent state, never re-evaluated) keeps showing as tradeable while price collapses
        through it, and the auto-trader would enter an already-failed setup. Config `retest_reversal_invalidate`
        (default ON). Gates the SIGNAL only; an open position has its own protective stop."""
        if not bool(self.config.get('retest_reversal_invalidate', True)):
            return
        if not st.stop or not st.confirmed_side:
            return
        reversed_past_stop = (candle.close < st.stop) if st.confirmed_side == 'LONG' \
            else (candle.close > st.stop)
        if reversed_past_stop:
            st.reason = 'Breakout reversed — price closed past the stop; retest no longer valid'
            st.state = 'RETRACTED'
            st.retest_provisional = False
            self._event(st, 'RETRACTED', candle.at + self.bar_delta, st.reason, st.stop)
            st.entry = st.stop = st.target = st.net_rr = None   # a dead row offers no levels

    def _evaluate_retest(self, st: SymbolState, c: Candle, now: datetime,
                         provisional: bool = False, first_seen: bool = True):
        """`first_seen=False`: the authoritative re-run of a bar that was already judged live. It only
        validates or overturns that verdict; how long the authoritative copy took to arrive is irrelevant."""
        if st.state in ('RETEST_READY', 'FAILED', 'EXPIRED', 'RISK_FAIL'):
            return
        # A retest comes AFTER the breakout. REST history can lag the live stream by minutes or hours, so
        # authoritative copies of bars from before the breakout bar closed may arrive once it is confirmed;
        # read as a "retest" they produced a RETEST_READY stamped hours in the past (BEL, 2026-12-11).
        if st.confirmed_at is not None and c.at < st.confirmed_at:
            return
        op = st.opening
        assert op is not None
        st.retest_bar_ts = int(c.at.timestamp())
        st.retest_provisional = provisional
        prov_tag = 'PROVISIONAL (live) — ' if provisional else ''
        age = (c.at + self.bar_delta - st.confirmed_at).total_seconds() / 60
        if age > self.config['retest_expiry_minutes']:
            st.state, st.reason = 'EXPIRED', 'No clean retest in allowed window'
            st.entry = st.stop = st.target = st.net_rr = None
            self._event(st, 'EXPIRED', c.at + self.bar_delta, st.reason,
                        op.high if st.confirmed_side == 'LONG' else op.low,
                        provisional=provisional)
            return
        tol = self.config['retest_tolerance_pct'] / 100
        if st.confirmed_side == 'LONG':
            if c.close < op.high * (1 - tol):
                st.state, st.reason = 'FAILED', 'Retest candle closed below ORH support'
                st.entry = st.stop = st.target = st.net_rr = None
                self._event(st, 'FAILED', c.at + self.bar_delta, st.reason, op.high,
                            provisional=provisional)
                return
            retest_ok = c.low <= op.high * (1 + tol) and c.close >= op.high
        else:
            if c.close > op.low * (1 + tol):
                st.state, st.reason = 'FAILED', 'Retest candle closed above ORL resistance'
                st.entry = st.stop = st.target = st.net_rr = None
                self._event(st, 'FAILED', c.at + self.bar_delta, st.reason, op.low,
                            provisional=provisional)
                return
            retest_ok = c.high >= op.low * (1 - tol) and c.close <= op.low
        if not retest_ok:
            return
        # A retest is only tradeable when it is seen as it happens. If REST delivered this bar long after
        # it closed, and it was never judged live (`first_seen`), entering now would be at a price from the past: the
        # setup is spent, the same as a retest that never came.
        if self.mode == 'LIVE' and not provisional and first_seen:
            late = (now - (c.at + self.bar_delta)).total_seconds()
            if late > float(self.config.get('auto_trade_fresh_seconds', 300) or 300):
                st.state = 'EXPIRED'
                st.reason = (f"Retest at {(c.at + self.bar_delta).strftime('%H:%M')} was only seen "
                             f'{int(late // 60)} min later — too late to enter')
                st.entry = st.stop = st.target = st.net_rr = None
                self._event(st, 'EXPIRED', c.at + self.bar_delta, st.reason,
                            op.high if st.confirmed_side == 'LONG' else op.low)
                return
        entry = c.close
        # Retest enters at the OR level; stop / nearest prior-session target / net-R:R are priced by the
        # shared helper (orb_stop_mode honoured) — the identical math the aggressive CONFIRMED entry uses.
        stop, target, rr = self._breakout_levels(st, op, entry, st.confirmed_side, c.low, c.high)
        st.entry, st.stop, st.target, st.net_rr = entry, stop, target, rr
        # Level Engine (flag `use_level_engine`): ENRICH + FALL BACK. A confluence plan re-prices
        # entry/stop/target; if none is found, the retest FORMULA stands (entry at the OR level, stop/
        # target from `_breakout_levels`) — ORB still trades the retest. (Not authoritative: retests are
        # rare, so blocking the non-confluence ones left ORB at ~0 trades.) Flag OFF = formula only.
        if level_engine.enabled(self.config):
            lp = self._level_plan(st, op, entry, st.confirmed_side)
            if lp is not None:
                entry, stop, target, rr = lp.entry, lp.stop, lp.targets[0], lp.rr
                st.entry, st.stop, st.target, st.net_rr = entry, stop, target, rr
        if rr is None or rr < self.config['min_net_reward_risk']:
            st.state = 'RISK_FAIL'
            st.reason = (prov_tag + ('No known prior-session target above/below entry'
                         if rr is None else f"Nearest-target net R:R {rr:.2f} < {self.config['min_net_reward_risk']:g}"))
        else:
            st.state = 'RETEST_READY'
            st.reason = (prov_tag + f'Price retested OR, nearest prior-session target supports '
                         f'net {rr:.2f}:1 (ESTIMATE ONLY). Check MIS, spreads, resistance.')
        st.side = st.confirmed_side
        st.pre_retest_score = st.score
        st.score = max(st.score, 80 if st.state == 'RETEST_READY' else 40)
        self._event(st, st.state, c.at + self.bar_delta, st.reason,
                    op.high if st.side == 'LONG' else op.low, provisional=provisional)

    def needs_verification(self, symbol: str) -> bool:
        with self.lock:
            st = self.states[symbol]
            if not st.opening or not st.last_tick or st.stale or st.state == 'SESSION_CONSUMED':
                return False
            if self.mode == 'LIVE' and (now_ist() - st.last_tick.time).total_seconds() > \
                    self.config['market_feed_stale_seconds']:
                return False
            if st.confirmed_at and st.state not in ('RETEST_READY', 'FAILED', 'EXPIRED', 'RISK_FAIL'):
                return True
            p = st.last_tick.price
            buf = self.config['near_boundary_pct'] * 2 / 100
            return ((abs(p - st.opening.high) / st.opening.high <= buf) or
                    (abs(p - st.opening.low) / st.opening.low <= buf))

    def enable_late_start(self, until: datetime) -> int:
        """The scanner's FIRST start of the day came after the opening range (a late broker login, say at
        09:47). The bars after the range were never watched, and on the normal path they would be filed as
        "old, never seen live" - so a breakout at 09:35 would never be recognised and its 09:52 retest never
        traded. Instead every stock's bars from the end of its opening range up to `until` (including the bar
        in progress then) are marked exactly like the bars of a restart gap: the reconcile loop fetches their
        official candles and runs them through the normal path, in order. A breakout is confirmed (no trade
        on a breakout; the trade is the retest), a close back inside the range fails it, and a retest that
        completed before the start is first seen too late to trade (the existing lateness rule). Stocks
        whose range is anchored later (their first REST fetch) are marked at that moment. Returns the number
        of bars marked now."""
        with self.lock:
            self.late_start_until = until
            return sum(self._mark_late_gap(st) for st in self.states.values() if st.opening is not None)

    def _mark_late_gap(self, st) -> int:
        """(Caller holds the lock.) Called the moment a stock's opening range is set. Marks the bars after the
        range that were never judged against it as gap bars awaiting their official candles:
          * late first start (`late_start_until` set): every bar from the end of the range up to that moment
            (including the bar in progress then) that has no official candle yet;
          * any day, and after a late start's moment too: a LIVE copy of a bar after the range that arrived
            while the range was still missing (the anchor came late from REST) - it was stored but never
            tested for a breakout. Its official copy now gets that test instead of being taken as judged.
        A bar that already has its official candle is left alone."""
        if st.opening is None or st.state in (
                'RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED', 'SESSION_CONSUMED',
                'SESSION_CLOSED', 'FILTERED', 'HALTED'):
            return 0
        or_end = market_dt(self.session, self.config['open_range_start']) + timedelta(minutes=self.or_minutes)
        first = int(or_end.timestamp())
        until = self.late_start_until
        until_ts = int(until.timestamp()) if until is not None else first - 1   # includes the bar in progress
        last = max([until_ts] + [t for t in st.provisional_ts if t >= first])
        marked = 0
        for ts in range(first, last + 1, self.bar_seconds):
            unofficial = ts not in st.completed or ts in st.provisional_ts
            if ts > until_ts and ts not in st.provisional_ts:
                continue                                           # outside a late start: only unjudged live copies
            if unofficial and ts not in st.gap_ts:
                st.provisional_ts.add(ts)
                st.gap_ts.add(ts)
                marked += 1
        return marked

    GAP_DEFERRALS_BEFORE_JUDGING = 2

    def _judge_gap_without_ticks(self, st, ts: int, provisional: bool) -> bool:
        """(Caller holds the lock.) A gap bar (restart gap or late start) whose stock has no fresh live tick
        is deferred - but not forever. A stock that never ticks (illiquid, or its feed is down) would keep its
        gap bars marked all day and be re-fetched every pass (FYERS budget). After it has been deferred
        GAP_DEFERRALS_BEFORE_JUDGING times (about 20 s of retries), it is judged on its OFFICIAL candle: an
        official candle is a fact about the past, so a breakout or a failure back inside the range is
        recorded from it with the bar's own volume and VWAP. What it cannot give is a live price, so a retest
        judged this way is never made tradeable (`_no_price_no_trade`). Never applies to live copies or to
        bars outside a gap."""
        if provisional or ts not in st.gap_ts:
            return False
        key = (st.info.symbol, ts)
        n = self._gap_defers.get(key, 0) + 1
        self._gap_defers[key] = n
        if n <= self.GAP_DEFERRALS_BEFORE_JUDGING:
            return False
        self._gap_defers.pop(key, None)
        st.provisional_ts.discard(ts)
        return True

    def _no_price_no_trade(self, st, candle) -> None:
        """A retest judged from an official candle while the stock has no fresh live tick cannot be entered:
        there is no live price to enter at. It is recorded as expired, like a retest seen too late."""
        if st.state != 'RETEST_READY':
            return
        op = st.opening
        st.state = 'EXPIRED'
        st.reason = (f"Retest at {(candle.at + self.bar_delta).strftime('%H:%M')} judged from the official candle "
                     'with no live price for the stock - not tradeable')
        st.entry = st.stop = st.target = st.net_rr = None
        self._event(st, 'EXPIRED', candle.at + self.bar_delta, st.reason,
                    op.high if st.confirmed_side == 'LONG' else op.low)

    def gap_pending(self, symbol: str, upto: int = None) -> bool:
        """True while this stock still has bars from a restart gap waiting for their official candles
        (`upto`: only bars that started at or before this epoch, i.e. bars that have closed)."""
        with self.lock:
            st = self.states.get(symbol)
            return bool(st and st.gap_ts and any(g in st.provisional_ts and (upto is None or g <= upto)
                                                 for g in st.gap_ts))

    def signal_pending(self, symbol: str) -> bool:
        """True while a fired provisional signal on this stock awaits its official candle."""
        with self.lock:
            st = self.states.get(symbol)
            return bool(st and (st.confirm_provisional or st.retest_provisional))

    def pending_reconcile(self, symbol: str) -> bool:
        """Symbols REST reconciliation must re-fetch this cycle: those with a FIRED-but-unvalidated
        provisional breakout/retest signal, or a confirmed setup still tracking toward its retest.

        Deliberately NARROWER than needs_verification (which returns True for ANY symbol merely within
        ~0.7% of its opening range — most of the universe, most of the day). A breakout is always
        detected first by the websocket (ingest_live_bar fires the PROVISIONAL signal and sets
        confirm_provisional/retest_provisional); REST only validates it afterwards. So a near-boundary
        symbol with no fired provisional has nothing to validate — and the moment it breaks out on the
        websocket it re-enters this set. This keeps REST spend proportional to real signals, not to the
        ~80 symbols/bar that just hover near their range (which is what exhausted the daily budget)."""
        with self.lock:
            st = self.states.get(symbol)
            if st is None or not st.opening or st.state == 'SESSION_CONSUMED':
                return False
            if st.confirm_provisional or st.retest_provisional:
                return True                                  # a fired provisional awaiting validation
            if st.gap_ts and any(g in st.provisional_ts for g in st.gap_ts):
                return True                                  # bars missed while the scanner was down
            if st.confirmed_at and st.state not in ('RETEST_READY', 'FAILED', 'EXPIRED', 'RISK_FAIL', 'RETRACTED'):
                return True                                  # confirmed, tracking toward the retest
            return False

    def _ticket_size(self, st: SymbolState) -> dict:
        """Suggested qty + rupee risk for the full ticket (manual trade; no auto-orders)."""
        if not st.entry or not st.stop:
            return {'qty': None, 'risk_budget': None, 'risk_amount': None}
        s = position_size(st.entry, st.stop, self.config.get('capital_inr', 0),
                          self.config.get('risk_pct', 0))
        return {'qty': s['qty'] or None, 'risk_budget': s['risk_budget'],
                'risk_amount': s['actual_risk']}

    def replay(self, symbol: str) -> dict:
        """One symbol's whole session, bar by bar: completed candles plus every state transition
        with the reasoning behind it.

        This is the trade debugger's data source. The scrubber replays the session so a user can
        see exactly what the engine saw at the moment it fired — or refused to. Events carry an
        epoch `t` so the UI can align them to the bar that produced them; provisional bars are
        flagged so a retraction reads as 'this bar was live-only and the authoritative one
        disagreed' rather than an unexplained reversal.
        """
        with self.lock:
            st = self.states.get(symbol)
            if st is None:
                return {}
            bars = sorted(st.completed.values(), key=lambda c: c.at)
            candles = [{'t': int(c.at.timestamp()), 'open': c.open, 'high': c.high, 'low': c.low,
                        'close': c.close, 'volume': c.volume,
                        'provisional': int(c.at.timestamp()) in st.provisional_ts}
                       for c in bars]
            events = []
            for e in self.events:
                if e.symbol != symbol:
                    continue
                try:
                    at = datetime.strptime(e.time, '%Y-%m-%d %H:%M:%S').replace(tzinfo=IST)
                except ValueError:
                    continue   # a malformed restored row must not break the whole replay
                events.append({**asdict(e), 't': int(at.timestamp())})
            events.sort(key=lambda e: e['t'])
            op = st.opening
            # Is this session still producing bars? The UI polls to follow along live, and must
            # stop once the day is done rather than re-fetching an unchanging payload forever.
            # One bar of slack past the close so the final bar's reconciliation still arrives.
            sess_close = self.config.get('session_close') or '15:30'
            wall = now_ist()
            live = (wall.date() == self.session and
                    wall < market_dt(self.session, sess_close) + self.bar_delta)
            return {
                'symbol': symbol, 'session': self.session.isoformat(), 'mode': self.mode,
                'live': live,
                'opening': ({'t': int(op.at.timestamp()), 'high': round(op.high, 2),
                             'low': round(op.low, 2), 'minutes': self.or_minutes} if op else None),
                'candles': candles, 'events': events,
                'final': {'state': st.state, 'side': st.side, 'score': st.score,
                          'reason': st.reason, 'entry': st.entry, 'stop': st.stop,
                          'target': st.target,
                          'net_rr': round(st.net_rr, 2) if st.net_rr is not None else None},
                'info': {'industry': st.info.industry, 'atr_pct': st.info.daily_atr_pct,
                         'turnover_cr': st.info.median_turnover_cr},
                'bar_minutes': self.bar_minutes,
            }

    def _blocking_gate(self, st: SymbolState, width, rr):
        """P3: the single gate currently stopping this symbol from reaching a tradeable RETEST_READY (None
        when it's tradeable). Makes 'why is X stuck?' a queryable field instead of only a prose reason."""
        if st.state == 'RETEST_READY':
            return None
        if st.state == 'RISK_FAIL':
            return 'reward_risk'          # retested, but net R:R < min
        if st.state in ('FAILED', 'EXPIRED', 'RETRACTED'):
            return st.state.lower()       # breakout/retest invalidated
        if width is not None and not (self.config['min_open_range_width_pct'] <= width
                                      <= self.config['max_open_range_width_pct']):
            return 'or_width'
        if st.rvol is not None and st.rvol < self.rvol_th.get('watch', 1):
            return 'rvol_below_watch'
        if st.opening is None:
            return 'no_opening_range'
        return 'awaiting_breakout'        # WATCH/READY/BREAKOUT_PENDING/NONE — approaching, not yet confirmed

    def _decision(self, st: SymbolState) -> dict:
        """P3 live-observability DECISION RECORD: the key gates behind this symbol's state, each value vs its
        threshold, plus the single blocking gate — so the radar/debug shows exactly WHY (feeds #1 tuning)."""
        op = st.opening
        width = round((op.high - op.low) / op.open * 100, 3) if op else None
        rr = st.net_rr
        return {
            'blocked_by': self._blocking_gate(st, width, rr),
            'rvol': round(st.rvol, 2) if st.rvol is not None else None,
            'rvol_thresholds': {'watch': self.rvol_th.get('watch'), 'ready': self.rvol_th.get('ready'),
                                'confirm': self.rvol_th.get('confirm')},
            'or_width_pct': width,
            'or_width_band': [self.config['min_open_range_width_pct'], self.config['max_open_range_width_pct']],
            'distance_pct': st.distance_pct,
            'boundaries': {'near': self.config['near_boundary_pct'], 'ready': self.config['ready_boundary_pct']},
            'net_rr': round(rr, 2) if rr else None,
            'min_rr': self.config['min_net_reward_risk'],
            'vwap_aligned': (None if (st.vwap is None or not st.last_tick or st.side not in ('LONG', 'SHORT'))
                             else ((st.last_tick.price >= st.vwap) == (st.side == 'LONG'))),
        }

    def snapshot(self, reference_time: datetime | None = None):
        with self.lock:
            now = (reference_time or now_ist()).astimezone(IST)
            rows = []
            for st in self.states.values():
                t = st.last_tick
                stale = (t is None or
                         (self.mode == 'LIVE' and
                          (now - t.time).total_seconds() > self.config['market_feed_stale_seconds']))

                # Determine visible state (for filtering/priority)
                if self.halted:
                    visible = 'HALTED'
                elif st.state == 'SESSION_CLOSED':
                    visible = 'SESSION_CLOSED'
                elif stale and self.mode == 'LIVE':
                    visible = 'STALE' if st.opening else st.state
                else:
                    # Keep the actual state (don't change RETEST_READY to SIGNAL_AGED)
                    visible = st.state

                # Calculate entry status for smart display
                entry_status = None
                signal_age_sec = None
                if st.last_signal_time is not None:
                    signal_age_sec = round((now - st.last_signal_time).total_seconds())

                # For RETEST_READY signals, provide contextual status based on age
                if st.state == 'RETEST_READY' and signal_age_sec is not None:
                    if signal_age_sec <= 120:  # 0-2 minutes: Fresh
                        entry_status = 'fresh'
                    elif signal_age_sec <= 300:  # 2-5 minutes: Aging
                        entry_status = 'aging'
                    else:  # >5 minutes: Entry window closed
                        entry_status = 'aged'
                rows.append({
                    'symbol': st.info.symbol, 'source': st.info.source,
                    'state': visible, 'underlying_state': st.state,
                    'side': st.side, 'score': st.score,
                    'price': round(t.price, 2) if t else None,
                    'orh': round(st.opening.high, 2) if st.opening else None,
                    'orl': round(st.opening.low, 2) if st.opening else None,
                    'rvol': round(st.rvol, 2) if st.rvol is not None else None,
                    'vwap_proxy': round(st.vwap, 2) if st.vwap else None,
                    'distance_pct': st.distance_pct,
                    'turnover_cr': st.info.median_turnover_cr,
                    'last_tick_ist': t.time.strftime('%H:%M:%S') if t else None,
                    'reason': st.reason, 'entry': st.entry, 'stop': st.stop,
                    'target': st.target, 'net_rr': round(st.net_rr, 2) if st.net_rr else None,
                    'stale': bool(stale),
                    'provisional': bool(st.confirm_provisional or st.retest_provisional),
                    # Seconds since this state was reached (uses the engine's own clock, so it's
                    # correct in both LIVE and accelerated SIMULATION time). Lets the alert dispatcher
                    # skip a stale CONFIRMED that has sat on the radar for hours.
                    'signal_age_sec': signal_age_sec,
                    # a live retest was announced and then withdrawn by the official candle (alerts stand down)
                    'retest_withdrawn': bool(st.retest_withdrawn),
                    # wall-clock time of the row's last state change. A late official candle stamps its event
                    # with the BAR's time (maybe hours ago); this says when the change actually happened.
                    'state_changed_at': st.state_changed_at.isoformat() if st.state_changed_at else None,
                    # Entry status for smart display: 'fresh' (0-2m), 'aging' (2-5m), 'aged' (>5m), or None
                    'entry_status': entry_status,
                    'decision': self._decision(st),   # P3: structured "why this state / what's blocking"
                    **self._ticket_size(st)
                })
            priority = {'RETEST_READY': 0, 'CONFIRMED': 1, 'BREAKOUT_PENDING': 2,
                        'READY': 3, 'WATCH': 4, 'RISK_FAIL': 5, 'FAILED': 6}
            # An unchanged persistent state after the configured cutoff is not
            # a current actionable opportunity, even with a recent websocket tick.
            if self.mode == 'LIVE' and now > market_dt(self.session, self.config['new_signals_stop']) + timedelta(
                    minutes=self.config['retest_expiry_minutes']):
                priority = {}
            actionable = [r for r in rows if r['state'] in priority and not r['stale']]
            actionable.sort(key=lambda r: (priority[r['state']], -r['score']))
            counts = defaultdict(int)
            for r in rows:
                counts[r['state']] += 1
            return {'mode': self.mode, 'session': self.session.isoformat(),
                    'server_time_ist': now.strftime('%Y-%m-%d %H:%M:%S'),
                    'feed_health': self.feed_health, 'halted': self.halted,
                    'new_signals_stop': self.config['new_signals_stop'],
                    'session_closed': self.mode in ('LIVE', 'SIMULATION') and now >= market_dt(self.session, self.config['new_signals_stop']) + timedelta(minutes=self.config['retest_expiry_minutes']),
                    'monitored': len(rows),
                    'morning_monitored': sum(r['source'] == 'MORNING' for r in rows),
                    'received_ticks': sum(bool(st.last_tick) for st in self.states.values()),
                    'anchors_ready': sum(bool(st.opening) for st in self.states.values()),
                    'baselines_ready': sum(baseline_has_data(self.baselines.get(s), self.rvol_cfg.mode)
                                           for s in self.states),
                    'active_candidates': len(actionable),
                    'counts': dict(counts), 'top5': actionable[:5],
                    'all': sorted(rows, key=lambda r: (-r['score'], r['symbol'])),
                    'events': [asdict(e) for e in sorted(self.events[-150:],
                                                          key=lambda e: e.time, reverse=True)],
                    'notes': self.notes[:10]}
