"""Deterministic five-minute opening-range radar.

No order placement. Live alerts are only hypotheses; execution requires manual checking.
"""
from __future__ import annotations
import threading
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import Callable
from . import levels as level_engine
from .models import Candle, Instrument, Signal, SymbolState, Tick
from .risk import position_size
from .rvol import RvolConfig, baseline_has_data, in_session, rvol_runtime, rvol_thresholds, today_complete
from .utils import IST, bar_start, market_dt, now_ist, signal_bar_minutes


SIGNAL_STATES = {'WATCH', 'READY', 'BREAKOUT_PENDING', 'CONFIRMED',
                 'RETEST_CANDIDATE', 'RETEST_READY', 'RISK_FAIL', 'FAILED',
                 'EXPIRED', 'RETRACTED'}
PERSISTENT_STATES = {'CONFIRMED', 'RETEST_CANDIDATE', 'RETEST_READY',
                     'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED', 'SESSION_CONSUMED'}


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
                 if c.at.date() == candle.at.date() and in_session(c.at)
                 and c.at <= candle.at}
        today[candle.at] = candle
        if self.rvol_cfg.mode != 'per_bar' and not today_complete([today[k] for k in sorted(today)], baseline):
            return None        # bars missing (a restart): a cumulative sum would be understated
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
        """Stop / nearest prior-session target / net-R:R for an entry at `entry` - the FORMULA ticket.
        Used for the breakout (CONFIRMED) ticket, and for the retest when the Level Engine is off
        (`use_level_engine` false; with it on - the shipped setting - the retest is priced by the Level Engine
        instead, see `_price_retest`). `ref_low`/`ref_high` are the signal candle's wick (the retest candle, or
        the confirming candle for a breakout entry). The target is the NEAREST prior-session level ahead (None
        when there is none - then rr is None and there is no trade).

        Stop placement (orb_stop_mode):
          'structure': stop at the structural level (just beyond the OR level / the signal wick), then floored
              at `orb_min_stop_pct` % of price only (the hair-trigger guard: ANGELONE 0.23% -> qty 2207). No
              ATR widening - the way a discretionary trader places it. (Key `orb_structure_floor_pct_only`; false
              restores the old floor that also took the ATR term.)
          'atr_floor': the structural stop WIDENED to at least `intraday_atr_stop_mult` x daily ATR, and floored
              at the larger of `orb_min_stop_pct` % and `orb_min_stop_atr_mult` x daily ATR. (Before 2026-12-19
              'structure' also took the ATR floor, which made the two modes identical - audit O-A5; setting
              'atr_floor' gives exactly that old stop.)
          With `orb_stop_beyond_liquidity` (key absent = off; config.json ships it ON) the stop is then moved
          beyond the OPPOSITE OR boundary when that is farther.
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
        # 'structure' floors at the % of price only; 'atr_floor' also at a fraction of DAILY ATR.
        min_dist = entry * (self.config.get('orb_min_stop_pct', 0.4) or 0) / 100.0
        pct_only = stop_mode == 'structure' and bool(self.config.get('orb_structure_floor_pct_only', True))
        if not pct_only:
            min_dist = max(min_dist, entry * (st.info.daily_atr_pct or 0) / 100.0
                           * (self.config.get('orb_min_stop_atr_mult', 0.5) or 0))
        if min_dist > 0:
            stop = (entry - min_dist) if (side == 'LONG' and stop > entry - min_dist) else \
                   (entry + min_dist) if (side == 'SHORT' and stop < entry + min_dist) else stop
        # Sweep-aware stop (orb_stop_beyond_liquidity): widen the stop BEYOND the OPPOSITE OR boundary —
        # the obvious liquidity shelf where the crowd's breakout stops sit — so a sweep of the range that
        # then reverses doesn't stop us out. Wider risk => lower R:R / fewer trades: a deliberate trade-off.
        # OFF when the key is absent; config.json ships it ON. rr (below) is computed against this final stop.
        if bool(self.config.get('orb_stop_beyond_liquidity', False)):
            liq = op.low * (1 - wick_buf) if side == 'LONG' else op.high * (1 + wick_buf)
            stop = min(stop, liq) if side == 'LONG' else max(stop, liq)
        cost_pct = self.config['estimated_roundtrip_cost_pct']
        target = targets[0] if targets else None
        if targets and bool(self.config.get('orb_stop_before_target', True)):
            # The stop above is final (far-side included); the target is the NEAREST level that clears the minimum
            # against it - farther levels are tried in order, as in the Level Engine. With none clearing it, the
            # nearest is reported (its rr fails the gate: no trade).
            target = next((t for t in targets if level_engine.rr_meets(
                level_engine.net_rr(entry, stop, t, side, cost_pct), self.config['min_net_reward_risk'])), targets[0])
        rr = None
        if target:
            cost = entry * cost_pct / 100
            reward = ((target - entry) if side == 'LONG' else (entry - target)) - cost
            risk = abs(entry - stop) + cost
            if risk > 0:
                rr = reward / risk
        return stop, target, rr

    def _level_plan(self, st: SymbolState, op, entry: float, side: str, upto: datetime | None = None,
                    fixed_entry: bool = False):
        """Build a Level-Engine trade plan from the full ORB confluence pool: intraday completed
        candles (→ EMA / volume profile / EQH-EQL), Fib pivots (prior-day OHLC), the opening range,
        prior-session S/R, and the SMC engine's order blocks / FVGs (via `smc_provider`).
        `upto`: only candles up to and including that bar - the ticket of a retest is priced from what was known
        when the retest bar closed, also when its official copy is judged later and newer bars are stored (audit
        O-B4). (The SMC blocks/gaps come from the SMC engine as they are now; they are not time-sliced.)
        `fixed_entry`: the entry is `entry` itself (the LIMIT at the OR edge), never snapped.
        Returns None when no plan can be made; a plan with no targets when no real level qualifies."""
        candles = [st.completed[k] for k in sorted(st.completed)
                   if upto is None or st.completed[k].at <= upto]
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
            order_blocks=obs, fvgs=fvgs, extra_levels=extra, fixed_entry=fixed_entry)

    def _attach_breakout_ticket(self, st: SymbolState, side: str, candle: Candle):
        """Price the breakout (CONFIRMED) entry itself and attach it to the state, so auto-trade with
        trigger=CONFIRMED can enter on the breakout instead of only on a later retest. Entry is a LIMIT at
        the OR edge (`orb_entry_limit_at_level`; off = the confirming close) - the order rests there and is filled
        by the retest; stop/target/net-R:R come from the shared pricing. Gated by the SAME net-R:R
        floor as the retest: if the breakout entry doesn't clear it (or there's no prior-session
        target), the ticket is left UNSET and the signal simply waits for a tighter-risk retest entry
        — exactly the pre-fix behaviour for those breakouts. Idempotent: safe to re-run when an
        authoritative bar validates a provisional confirmation (re-prices off the authoritative bar)."""
        op = st.opening
        if op is None:
            st.entry = st.stop = st.target = st.net_rr = None
            return
        # One entry rule for every ORB ticket (owner, 2026-12-19): a LIMIT at the OR edge, not the breakout close.
        entry = self._retest_level(st, side) if self._entry_at_level() else candle.close
        stop, target, rr = self._breakout_levels(st, op, entry, side, candle.low, candle.high)
        st.target_synthetic = False
        if level_engine.rr_meets(rr, self.config['min_net_reward_risk']):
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
        st.invalidation_ts.clear()               # flags / held bars belonged to the withdrawn retest
        st.held_ts.clear()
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
        if (bool(self.config.get('orb_late_copy_rejudges', True)) and st.confirmed_at and st.retest_provisional
                and st.retest_bar_ts and st.confirm_bar_ts < ts < st.retest_bar_ts
                and st.state in ('RETEST_READY', 'RISK_FAIL')
                and self._retest_verdict(st, candle) == 'failed'):
            # Audit O-B3: the official copy of an EARLIER bar (N+1) arrives after a live bar (N+2) already gave the
            # retest verdict, and it closed back inside the range: the breakout FAILED before the live retest, which
            # is therefore void. (It used to be ignored, leaving a retest of a failed breakout on the radar.) A late
            # copy that merely shows a retest, or nothing, changes nothing: the live retest at the same OR level
            # stands, and what price did AFTER the retest is judged only by bars after it.
            st.state = 'CONFIRMED'
            st.retest_provisional = False
            self._evaluate_retest(st, candle, wall, provisional=False)     # -> FAILED; its levels are cleared
            return
        if ts == st.retest_bar_ts and st.retest_provisional and st.confirmed_at:
            # Re-run the retest on the authoritative bar; it may validate or overturn it.
            held = sorted(st.held_ts)           # later bars that waited for this verdict (see below)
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
            # The retest is settled. Bars after it that arrived while it was provisional were held, not judged
            # against its unvalidated live levels: judge them now, in order, against the settled ticket (a
            # live copy only flags; its official copy decides, as for any bar).
            for t in held:
                if st.state != 'RETEST_READY' or st.retest_provisional:
                    break
                bar = st.completed.get(t)
                if bar is not None:
                    self._standing_retest_bar(st, bar, t, provisional=t in st.provisional_ts)
            return
        if st.confirmed_at and st.state == 'RETEST_READY':
            # The official copy of a bar first seen live: judge the standing retest on it (once - this copy
            # is no longer provisional, so a further delivery is ignored as "already stored").
            self._standing_retest_bar(st, candle, ts, provisional=False)
        elif st.confirmed_at and st.state not in (
                'RETEST_READY', 'RISK_FAIL', 'FAILED', 'EXPIRED', 'RETRACTED'):
            self._evaluate_retest(st, candle, wall, provisional=False)

    def ingest_closed_bar(self, symbol: str, candle: Candle,
                          observed_at: datetime | None = None, provisional: bool = False):
        """Ingest a COMPLETED candle (see _ingest_closed_bar). The RVOL the radar shows for a stock is that of
        its LATEST bar: a bar older than the latest one (a restart-gap or late-start official candle judged
        after newer live bars) is judged on its own RVOL, then the displayed figure goes back to the latest
        bar's instead of staying on the old bar's."""
        with self.lock:
            st = self.states.get(symbol)
            older = bool(st is not None and st.completed and int(candle.at.timestamp()) < max(st.completed))
            try:
                return self._ingest_closed_bar(symbol, candle, observed_at=observed_at, provisional=provisional)
            finally:
                if older and st is self.states.get(symbol) and st.completed:
                    st.rvol = self._rvol(st, st.completed[max(st.completed)])

    def _ingest_closed_bar(self, symbol: str, candle: Candle,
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
            if st.state == 'RETEST_READY':
                # A standing RETEST_READY is judged against every closed bar AFTER its retest bar: it is
                # withdrawn when price ran away from the entry or closed back through the stop. This is the
                # first sighting of this bar (a second delivery returned above as "already stored"); the
                # official copy of a bar first seen live is judged in `_reconcile` instead - so each bar is
                # judged exactly once, by its official candle.
                self._standing_retest_bar(st, candle, ts, provisional)
                return
            if st.state in ('RISK_FAIL', 'FAILED', 'EXPIRED',
                            'RETRACTED', 'SESSION_CONSUMED'):
                return
            if not (market_dt(self.session, self.config['watch_start']) <= candle.at <
                    market_dt(self.session, self.config['new_signals_stop'])):
                # A confirmed breakout just before the cutoff may retest shortly after.
                if not (st.confirmed_at is not None and
                        candle.at < market_dt(self.session, self.config['new_signals_stop']) +
                        timedelta(minutes=self.config['retest_expiry_minutes'])):
                    if (st.confirmed_at is not None and st.state == 'CONFIRMED' and candle.at >= st.confirmed_at
                            and bool(self.config.get('orb_expire_at_window_close', True))):
                        # Audit O-B5: a breakout confirmed in the last minutes (e.g. 14:55) whose retest window
                        # ran past the signal window was never closed off - it stayed CONFIRMED (tracked, offered
                        # to the CONFIRMED trigger) for the rest of the day. It ends here, as EXPIRED.
                        op = st.opening
                        st.state, st.reason = 'EXPIRED', 'No clean retest before the signal window closed'
                        st.entry = st.stop = st.target = st.net_rr = None
                        self._event(st, 'EXPIRED', candle.at + self.bar_delta, st.reason,
                                    op.high if st.confirmed_side == 'LONG' else op.low, provisional=provisional)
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

    def _standing_retest_bar(self, st: SymbolState, candle: Candle, ts: int, provisional: bool):
        """(Caller holds the lock; state is RETEST_READY.) Judge a standing retest against one closed bar.

        Only bars AFTER the retest bar count: a late official copy of an older bar (REST lagging the live
        stream) says nothing about what price did since the retest.

        Official bar: run the runaway check, then (if still standing) the reversal check.
        Provisional (live, built from ticks) bar: it must NOT withdraw a signal by itself - live candles can
        differ from the official ones. If it WOULD invalidate, the bar is remembered in `invalidation_ts`,
        which makes `pending_reconcile` true so the reconcile loop fetches the official candle; that copy
        then decides (in `_reconcile`). A quiet live bar costs no REST request."""
        if not st.confirmed_at or not st.retest_bar_ts or ts <= st.retest_bar_ts:
            return
        if st.retest_provisional:
            # The retest itself is still provisional: its entry / stop are the LIVE bar's and may change when
            # its official copy arrives. Do not judge a later bar against them - hold it; the retest's
            # official copy (`_reconcile`) settles the ticket and then judges the held bars in order.
            st.held_ts.add(ts)
            return
        if provisional:
            if self._runaway_pct(st, candle) is not None or self._reversed_past_stop(st, candle):
                st.invalidation_ts.add(ts)
            return
        st.invalidation_ts.discard(ts)
        self._check_retest_runaway(st, candle)           # ran more than retest_runaway_pct past the entry
        if st.state == 'RETEST_READY':                   # still standing? the opposite failure
            self._check_retest_reversal(st, candle)      # closed back through its own stop
        if st.state != 'RETEST_READY':
            st.invalidation_ts.clear()

    def _runaway_pct(self, st: SymbolState, candle: Candle):
        """How far (%) this bar closed past the entry in the trade direction, when that is more than
        `retest_runaway_pct`; else None."""
        runaway = float(self.config.get('retest_runaway_pct', 0) or 0)
        if runaway <= 0 or not st.entry or not st.confirmed_side:
            return None
        beyond = ((candle.close - st.entry) / st.entry * 100) if st.confirmed_side == 'LONG' \
            else ((st.entry - candle.close) / st.entry * 100)
        return beyond if beyond > runaway else None

    def _reversed_past_stop(self, st: SymbolState, candle: Candle) -> bool:
        if not bool(self.config.get('retest_reversal_invalidate', True)):
            return False
        if not st.stop or not st.confirmed_side:
            return False
        return (candle.close < st.stop) if st.confirmed_side == 'LONG' else (candle.close > st.stop)

    def _check_retest_runaway(self, st: SymbolState, candle: Candle):
        """Invalidate a RETEST_READY whose price has run too far PAST the entry to still be a clean retest
        fill. Without it a signal that broke out and ran away keeps showing as tradeable and the auto-trader
        would chase a limit that no longer fills. When a closed bar after the retest closes more than
        `retest_runaway_pct` beyond the entry (in the trade direction), mark it EXPIRED. 0 disables. Gates
        the SIGNAL only; open positions are unaffected. Called for every official bar after the retest bar,
        on both ingest paths, via `_standing_retest_bar`."""
        beyond = self._runaway_pct(st, candle)
        if beyond is not None:
            st.reason = f'Price ran {beyond:.2f}% past the retest entry — no longer a clean entry'
            st.state = 'EXPIRED'
            st.retest_provisional = False
            st.retest_invalidated = True
            self._event(st, 'EXPIRED', candle.at + self.bar_delta, st.reason, st.entry)
            st.entry = st.stop = st.target = st.net_rr = None   # a dead row offers no levels

    def _check_retest_reversal(self, st: SymbolState, candle: Candle):
        """Invalidate a RETEST_READY whose price has REVERSED back past its own stop — the breakout failed
        AFTER the signal became retest-ready, so the setup is dead (any entry would already be stopped out).
        The mirror of `_check_retest_runaway` (price running too far the OTHER way). Without this, a standing
        RETEST_READY keeps showing as tradeable while price collapses through it, and the auto-trader would
        enter an already-failed setup. Config `retest_reversal_invalidate` (default ON). Gates the SIGNAL
        only; an open position has its own protective stop. Called for every official bar after the retest
        bar, on both ingest paths, via `_standing_retest_bar`."""
        if self._reversed_past_stop(st, candle):
            st.reason = 'Breakout reversed — price closed past the stop; retest no longer valid'
            st.state = 'RETRACTED'
            st.retest_provisional = False
            st.retest_invalidated = True
            self._event(st, 'RETRACTED', candle.at + self.bar_delta, st.reason, st.stop)
            st.entry = st.stop = st.target = st.net_rr = None   # a dead row offers no levels

    def _true_retest(self) -> bool:
        """Owner decision (2026-12-19): a retest is price TRADING BACK TO the OR edge (key `orb_true_retest`,
        default on). Off = the old rule: any bar after the breakout whose low came within `retest_tolerance_pct`
        of the edge (82% fired on the very next bar; 52% never touched the edge - audit O-A1)."""
        return bool(self.config.get('orb_true_retest', True))

    def _entry_at_level(self) -> bool:
        """Owner decision (2026-12-19): the retest ticket's entry is a LIMIT at the retest level (the OR edge) - a
        price the retest actually traded - and reward:risk is computed from it (key `orb_entry_limit_at_level`,
        default on). Off = the old entry at the retest bar's close."""
        return bool(self.config.get('orb_entry_limit_at_level', True))

    def _retest_level(self, st: SymbolState, side: str | None = None) -> float:
        """The price a true retest must trade back to, and the LIMIT entry: the OR edge, moved outward by the
        touch tolerance `orb_retest_touch_pct` (default 0 = the edge itself; a positive value lets a low that
        stopped that % short of the edge count, and the limit then sits there, where such a touch fills)."""
        op = st.opening
        touch = float(self.config.get('orb_retest_touch_pct', 0.0) or 0.0) / 100.0
        return op.high * (1 + touch) if (side or st.confirmed_side) == 'LONG' else op.low * (1 - touch)

    def _retest_verdict(self, st: SymbolState, c: Candle) -> str | None:
        """Pure: what bar `c` (after the breakout) says about the retest - 'expired' (past the retest window),
        'failed' (closed back inside the range beyond `retest_tolerance_pct`), 'retest', or None (keep waiting).

        True retest (default): LONG - the bar's LOW traded at/below the retest level (ORH) and it CLOSED back at
        or above ORH; SHORT mirrors (HIGH at/above ORL, close at or below ORL)."""
        op = st.opening
        age = (c.at + self.bar_delta - st.confirmed_at).total_seconds() / 60
        if age > self.config['retest_expiry_minutes']:
            return 'expired'
        tol = self.config['retest_tolerance_pct'] / 100
        true = self._true_retest()
        if st.confirmed_side == 'LONG':
            if c.close < op.high * (1 - tol):
                return 'failed'
            reach = self._retest_level(st) if true else op.high * (1 + tol)
            return 'retest' if (c.low <= reach and c.close >= op.high) else None
        if c.close > op.low * (1 + tol):
            return 'failed'
        reach = self._retest_level(st) if true else op.low * (1 - tol)
        return 'retest' if (c.high >= reach and c.close <= op.low) else None

    @staticmethod
    def _zone_words(zone) -> str:
        """Which indicators make up a Level-Engine zone, for the reason text (e.g. 'PIVOT R1 + MTF day_high')."""
        out = []
        for m in (getattr(zone, 'members', None) or []):
            name = (getattr(m, 'meta', None) or {}).get('name') or (getattr(m, 'meta', None) or {}).get('src') or ''
            w = f"{getattr(m, 'kind', '?')}{(' ' + str(name)) if name else ''}"
            if w not in out:
                out.append(w)
        return ' + '.join(out[:4]) or 'confluence level'

    def _price_retest(self, st: SymbolState, op, entry: float, c: Candle):
        """Price the retest ticket at `entry`. Sets st.entry/stop/target/net_rr/target_synthetic and returns
        (tradeable, why_not, target_words). `why_not` is the honest RISK_FAIL reason."""
        side = st.confirmed_side
        min_rr = self.config['min_net_reward_risk']
        stop, target, rr = self._breakout_levels(st, op, entry, side, c.low, c.high)
        words = 'nearest prior-session level'
        synthetic = False
        no_level_rule = bool(self.config.get('orb_no_level_no_trade', True))
        lp = None
        if level_engine.enabled(self.config):
            upto = c.at if bool(self.config.get('orb_plan_from_retest_bar', True)) else None
            lp = self._level_plan(st, op, entry, side, upto=upto, fixed_entry=self._entry_at_level())
            if lp is not None and lp.targets:
                entry, stop, target, rr = lp.entry, lp.stop, lp.targets[0], lp.rr
                synthetic = bool(getattr(lp, 'target_synthetic', False))
                words = ('no prior level ahead - set at the minimum reward-to-risk' if synthetic
                         else self._zone_words((lp.zones_used or {}).get('target')))
            elif no_level_rule:
                # Owner decision: NO REAL LEVEL => NO TRADE. The Level Engine found no real level ahead that clears
                # the minimum against the stop really used - the formula ticket is not offered instead.
                if lp is None:
                    st.entry, st.stop, st.target, st.net_rr = entry, stop, None, None
                    st.target_synthetic = False
                    return False, 'No reward-to-risk plan could be made (too little intraday data)', words
                st.entry, st.stop, st.target, st.net_rr = lp.entry, lp.stop, None, lp.nearest_rr
                st.target_synthetic = False
                if lp.nearest_target is None:
                    return (False, f'No real level ahead of the entry {lp.entry:.2f} to target - no trade', words)
                return (False, f'No real level ahead clears net R:R {min_rr:g}: the nearest, '
                               f'{lp.nearest_target:.2f}, gives net R:R {self._rr_below(lp.nearest_rr or 0, min_rr)} '
                               f'against the stop {lp.stop:.2f}', words)
            # (legacy, orb_no_level_no_trade=false: no plan -> the formula ticket below stands)
        st.entry, st.stop, st.target, st.net_rr = entry, stop, target, rr
        st.target_synthetic = synthetic
        if level_engine.rr_meets(rr, min_rr):
            return True, '', words
        if rr is not None and not lp and bool(self.config.get('orb_stop_before_target', True)):
            return False, (f'No prior-session level ahead clears net R:R {min_rr:g}: the nearest, {target:.2f}, gives '
                           f'net R:R {self._rr_below(rr, min_rr)}'), words
        if rr is None:
            return False, ('No known prior-session level above the entry' if side == 'LONG'
                           else 'No known prior-session level below the entry'), words
        if synthetic:
            return False, (f'No prior level ahead; target set at the minimum reward-to-risk gives net R:R '
                           f'{self._rr_below(rr, min_rr)} against the final stop, below the minimum {min_rr:g}'), words
        return False, (f'Target {target:.2f} ({words}) gives net R:R {self._rr_below(rr, min_rr)} < {min_rr:g}'), words

    def _evaluate_retest(self, st: SymbolState, c: Candle, now: datetime,
                         provisional: bool = False, first_seen: bool = True):
        """Judge one bar after the breakout as the retest. `first_seen=False`: the authoritative re-run of a bar
        that was already judged live. It only validates or overturns that verdict; how long the authoritative
        copy took to arrive is irrelevant."""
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
        st.invalidation_ts.clear()               # a (re)judged retest: earlier bars' flags are not about it
        st.held_ts.clear()
        st.retest_invalidated = False
        prov_tag = 'PROVISIONAL (live) — ' if provisional else ''
        verdict = self._retest_verdict(st, c)
        if verdict == 'expired':
            st.state, st.reason = 'EXPIRED', 'No clean retest in allowed window'
            st.entry = st.stop = st.target = st.net_rr = None
            self._event(st, 'EXPIRED', c.at + self.bar_delta, st.reason,
                        op.high if st.confirmed_side == 'LONG' else op.low,
                        provisional=provisional)
            return
        if verdict == 'failed':
            st.state = 'FAILED'
            st.reason = ('Retest candle closed below ORH support' if st.confirmed_side == 'LONG'
                         else 'Retest candle closed above ORL resistance')
            st.entry = st.stop = st.target = st.net_rr = None
            self._event(st, 'FAILED', c.at + self.bar_delta, st.reason,
                        op.high if st.confirmed_side == 'LONG' else op.low, provisional=provisional)
            return
        if verdict != 'retest':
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
        # The ticket. Entry (default): a LIMIT at the retest level - the OR edge the retest bar traded at - so the
        # entry is a price that was really offered and reward:risk is measured from it. (Legacy: the bar's close.)
        level = self._retest_level(st)
        at_level = self._entry_at_level()
        entry = level if at_level else c.close
        ok, why, words = self._price_retest(st, op, entry, c)
        if not ok:
            st.state = 'RISK_FAIL'
            st.reason = prov_tag + why
        else:
            back = 'above ORH' if st.confirmed_side == 'LONG' else 'below ORL'
            how = (f'LIMIT entry {st.entry:.2f} at the OR edge' if at_level
                   else f'entry {st.entry:.2f} at the retest close')
            st.state = 'RETEST_READY'
            what = (f'Price traded back to the OR edge {level:.2f} and closed {back}' if self._true_retest()
                    else f'Price came within the retest tolerance of the OR edge and closed {back}')
            st.reason = (prov_tag + f'{what}. {how}; '
                         f'stop {st.stop:.2f}; target {st.target:.2f} ({words}); net {st.net_rr:.2f}:1 '
                         '(ESTIMATE ONLY). Check MIS, spreads, resistance.')
        st.side = st.confirmed_side
        st.pre_retest_score = st.score
        st.score = max(st.score, 80 if st.state == 'RETEST_READY' else 40)
        self._event(st, st.state, c.at + self.bar_delta, st.reason,
                    op.high if st.side == 'LONG' else op.low, provisional=provisional)

    @staticmethod
    def _rr_below(rr: float, min_rr: float) -> str:
        """A reward:risk that FAILED the gate, printed floored to 2 decimals so it always reads below the
        minimum: 0.49999999999999406 against 0.5 is "0.49", never "0.50" (which gave "net R:R 0.50 < 0.5")."""
        from decimal import Decimal, ROUND_FLOOR
        return str(Decimal(repr(float(rr))).quantize(Decimal('0.01'), rounding=ROUND_FLOOR))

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
        provisional breakout/retest signal, a confirmed setup still tracking toward its retest, or a
        standing RETEST_READY that a live bar says has run away / reversed through its stop (the official
        candle of that bar decides - see `_standing_retest_bar`).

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
            if st.state == 'RETEST_READY' and any(t > st.retest_bar_ts and t in st.provisional_ts
                                                  for t in st.invalidation_ts):
                return True                                  # a live bar says the standing retest is dead:
                                                             # fetch its official candle to decide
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
                    # the target is not a real level: no prior level ahead cleared the minimum reward:risk,
                    # so the Level Engine set it AT the minimum reward:risk (informational; see _evaluate_retest)
                    'target_synthetic': bool(st.target_synthetic and st.target is not None),
                    # a live bar says this standing retest ran away / closed through its stop; its official
                    # candle has been requested and will decide
                    'retest_invalidation_pending': bool(
                        st.state == 'RETEST_READY'
                        and any(t > st.retest_bar_ts and t in st.provisional_ts for t in st.invalidation_ts)),
                    # the standing retest was withdrawn by a LATER bar (ran away / closed through its stop),
                    # not overturned by its own official copy (alerting words / times the stand-down by this)
                    'retest_invalidated': bool(st.retest_invalidated and st.state in ('EXPIRED', 'RETRACTED')),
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
