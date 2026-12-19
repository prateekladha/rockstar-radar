"""Control Center backend (Phase 2 product).

Drives the exact same logic as the CLI (login, selection/watchlist, config, the live
scanner) but exposes it to a web UI so no terminal is needed. The proven `launch.py run`
scanner is managed as a subprocess and its live state is proxied, so the realtime engine
and rate-safety behavior are reused unchanged.

Per the 'design for public' principle, all state here is addressed through explicit paths
so a future multi-tenant layer can scope them per user without a rewrite.
"""
from __future__ import annotations
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from .fyers import (_auth_url, _exchange_and_save, _extract_auth_code, _login_creds,
                    _STATE_PATH)
from .selecting import SelectionError, load_morning_pins, normalize_morning_symbol
from .utils import ROOT, load_config, now_ist

_TIME_RE = re.compile(r'^(?:[01]\d|2[0-3]):[0-5]\d$')

# Editable config fields: key -> (kind, min, max). 'time' fields are HH:MM strings.
EDITABLE_CONFIG = {
    'max_symbols': ('int', 1, 100),
    'min_price_inr': ('num', 1, 100000),
    'min_median_daily_turnover_cr': ('num', 0, 100000),
    'min_daily_atr_pct': ('num', 0, 50),
    'max_daily_atr_pct': ('num', 0, 50),
    'max_industry_members': ('int', 1, 100),
    'open_range_start': ('time', None, None),
    'open_range_minutes': ('int', 1, 60),
    # Candle the state machine watches AFTER the opening range. False = 5-minute (default), the
    # original behaviour. True = the same breakout/retest rules tested every minute instead of
    # every five, so setups surface sooner — at the cost of needing all five minutes of the
    # opening range to have traded. The opening range is 09:15-09:20 either way.
    'use_one_minute_candles': ('bool', None, None),
    'watch_start': ('time', None, None),
    'new_signals_stop': ('time', None, None),
    'square_off_time': ('time', None, None),            # intraday force-flat time, paper AND live (default 15:00; never after 15:19)
    'new_trade_cutoff': ('time', None, None),           # no NEW auto entries at/after this IST time (default 14:30)
    'near_boundary_pct': ('num', 0, 10),
    'ready_boundary_pct': ('num', 0, 10),
    # (min_confirm_rvol / min_watch_rvol removed from the UI 2026-12-03 — the per-mode `rvol_thresholds`
    #  table supersedes them, so the fallback never fired. Kept in config.json only as a dead fallback.)
    'min_bar_turnover_cr': ('num', 0, 10000),
    'min_open_range_width_pct': ('num', 0, 50),
    'max_open_range_width_pct': ('num', 0, 50),
    'max_extension_pct': ('num', 0, 50),
    'retest_tolerance_pct': ('num', 0, 50),
    'retest_expiry_minutes': ('int', 1, 240),
    # Invalidate a RETEST_READY that REVERSED back past its own stop (breakout failed after becoming
    # retest-ready) so the auto-trader never enters an already-dead setup. Mirror of the runaway check.
    'retest_reversal_invalidate': ('bool', None, None),
    'min_net_reward_risk': ('num', 0, 100),
    'estimated_roundtrip_cost_pct': ('num', 0, 10),
    # Level Engine: price entry/stop/target from the CONFLUENCE of all levels (Fib pivots, order
    # blocks, FVG, volume profile VAH/VAL/POC, EQH/EQL, EMA 5/20, OR, prior-session S/R) instead of
    # the simple formula. ON = a confluence plan overrides the formula when found; the formula still
    # stands when none is found (never a no-trade). Applies to both ORB and SMC. Default ON.
    'use_level_engine': ('bool', None, None),
    # Faithful LuxAlgo SMC detectors (Issue #6): pivots (leg method), order blocks (extreme parsed bar
    # + volatility parsing), FVG (momentum + auto threshold), swing + internal structure, EQH/EQL —
    # matched to the LuxAlgo chart. OFF falls back to the legacy approximations. Default ON.
    'smc_faithful_detectors': ('bool', None, None),
    'capital_inr': ('num', 0, 1000000000),
    'risk_pct': ('num', 0.1, 10),
    'smc_risk_pct': ('num', 0.1, 10),      # SMC's own risk per trade (ORB uses risk_pct)
    # Account-level safety net. trading_halted = manual kill switch (blocks NEW entries; a global true stops
    # everyone, whatever a user's own switch says). daily_max_loss_pct = halt+FLATTEN when the day's net P&L
    # crosses -X% of capital (never off: 0 falls back to config.json's value, else 3%).
    # max_concurrent_positions / max_trades_per_day / consecutive_loss_pause = portfolio caps (off at 0).
    'trading_halted': ('bool', None, None),
    # Two-way sync ("one book"): adopt, protect and square off intraday positions the user places in the FYERS app.
    'fyers_one_book': ('bool', None, None),
    # Two-way sync: is the user's own stop-loss order in FYERS taken as an adopted position's stop ('stop'), or never
    # ('entry': it may be their entry for a reversal)?
    'fyers_opposite_stop_rule': ('choice', ('stop', 'entry'), None),
    'daily_max_loss_pct': ('num', 0.5, 20),   # 0 (= off) is not accepted: the kill switch always exists
    'max_concurrent_positions': ('int', 1, 100),
    'max_trades_per_day': ('int', 0, 1000),
    'consecutive_loss_pause': ('int', 0, 50),
    # auto_trade_trigger (RETEST_READY vs CONFIRMED) was removed from the editable settings 2026-12-02:
    # we only enter on RETEST_READY, and under the Level Engine entries fire on confluence. The engine
    # still defaults to RETEST_READY from config.json; it is just no longer a user-facing toggle.
    # Auto PAPER trading on SMC (Smart Money Concepts) opportunities — separate, opt-in strategy
    # alongside the ORB auto-trade. Enters LONG in a discount zone / SHORT in a premium zone once
    # the score clears `auto_trade_smc_min_score` and the net R:R clears the 2:1 gate. The stop
    # anchors to a fresh (unmitigated) order block when price is inside one, else falls back to
    # `auto_trade_smc_atr_stop_mult` x ATR from entry.
    # Per-strategy execution mode: manual (you place it), semi (engine prepares, you tap Confirm),
    # auto (engine fires). Live vs paper is the existing per-user trading_mode; the master on/off is the
    # existing auto_paper_trade. These only add the per-strategy + semi granularity.
    'orb_exec_mode': ('choice', ('manual', 'semi', 'auto'), None),
    'smc_exec_mode': ('choice', ('manual', 'semi', 'auto'), None),
    # Cap deployed capital to this % of the broker's ACTUAL available funds (live funds gate). 100 = no cap.
    'max_broker_capital_pct': ('num', 1, 100),
    # Swing (multi-day DELIVERY) trading out of the SAME account (server/capital.py: one account, one
    # capital). swing_share_pct = the share of the account swing aims to hold; intraday trades with the cash
    # left. manual = Off, no orders (default); advise = Manual: advice rows, you place each one; semi = orders
    # prepared, you confirm; auto = placed for you.
    'swing_share_pct': ('num', 0, 100),
    'swing_exec_mode': ('choice', ('manual', 'advise', 'semi', 'auto'), None),
    # (auto_trade_smc_min_score removed from the UI 2026-12-03 — with the Level Engine ON, SMC enters on
    #  OB-tap/sweep + R:R, not the score, so this gate did nothing. Kept in config.json for LE-off fallback.)
    'auto_trade_smc_atr_stop_mult': ('float', 0.5, 5.0),
    # SMC exit/entry shaping (data-driven from the 2026-11-23 live run — see docs/BACKTEST_FINDINGS.md).
    # 'smc_runner_target' lets winners ride to the stop/square-off instead of a fixed target (the
    # profit engine); 'smc_enforce_min_rr' keeps/drops the hard 2:1 reward:risk reject;
    # 'smc_block_reentry_after_stop' skips a symbol for the rest of the day once it took a stop
    # (kills the re-entry churn). All three are per-user overridable; config.json holds the default.
    'smc_runner_target': ('bool', None, None),
    'smc_enforce_min_rr': ('bool', None, None),
    'smc_block_reentry_after_stop': ('bool', None, None),
    # Only SHORT into a strong high / LONG off a strong low (skip weak levels likely to be swept).
    # Target the NEAREST opposing level (liquidity / opposing order block / swing), not the far range extreme.
    # Require real confluence at the SMC entry (levels stacking) INCLUDING volume profile — like ORB.
    # Hold SMC entries until the open settles (HH:MM) — avoids the first-minutes correlated burst.
    # Max NEW SMC entries per engine pass (0 = unlimited) — stops a burst of simultaneous entries.
    # Floor on dynamic-target RR: when smc_dynamic_target re-aims an open position's target toward the
    # nearest liquidity, it won't pull it in past this reward:risk (vs the structural stop). 1.0 = never
    # aim to make less than you risk; 0 disables the floor (old behavior, can create sub-1 RR positions).
    'smc_dynamic_target_min_rr': ('num', 0, 100),
    # Paper realism: effective trading capital = configured capital + today's realised auto P&L, so
    # sizing/budgets track booked gains/losses like a real broker's margin. ON by default. Does NOT move
    # the kill-switch loss-% baseline (that stays on the configured capital). Set false for a flat figure.
    'paper_capital_includes_realized': ('bool', None, None),
    # Live SMC dynamic target (default OFF): re-aim an open SMC position at the current nearest opposing
    # liquidity as levels evolve. Backtest flips SMC positive (-831->+2573); thin edge — watch under parity.
    'smc_dynamic_target': ('bool', None, None),
    # Stop placement. 'choice' is a case-sensitive enum (unlike 'enum', which upper-cases) because
    # the engines compare these against lowercase literals. SMC: order-block edge, then either a flat
    # ATR distance ('ob_atr') or the nearest swing ('structure'). ORB retest: structural level
    # widened to >= ATR floor ('atr_floor') or the bare structural level ('structure').
    'smc_stop_mode': ('choice', ('ob_atr', 'structure'), None),
    # Noise-clearing floor: widen the SMC stop to >= smc_atr_stop_floor_mult x the symbol's DAILY ATR
    # so an order-block/structure stop doesn't sit inside the 5m noise band (the hair-trigger stop-outs
    # that bled the SMC backtests). Off by default; mult default 0.5 (1.0 was best in validation).
    'smc_atr_stop_floor': ('bool', None, None),
    'smc_atr_stop_floor_mult': ('float', 0.0, 5.0),
    'orb_stop_mode': ('choice', ('atr_floor', 'structure'), None),
    'orb_struct_buffer_pct': ('num', 0, 5),
    # Max auto entries per symbol per day (both auto strategies share the count; only orders that filled
    # count); re-entry churn guard.
    'max_trades_per_symbol': ('int', 1, 20),
    # --- Paper→live parity (docs/PAPER_LIVE_PARITY.md) --------------------------------------------
    # Make paper auto-trading a faithful replica of a real FYERS INTRADAY order so paper P&L is
    # evidence of edge, not an artifact of optimistic simulation. All tunable without a code change.
    'paper_apply_charges': ('bool', None, None),        # deduct brokerage+statutory costs from paper P&L
    'paper_slippage_bps': ('num', 0, 500),              # adverse fill slippage on entries + market/stop exits
    'paper_margin_gate': ('bool', None, None),          # gate entries on REAL broker buying power (margin API)
    'intraday_leverage_floor': ('num', 0, 20),          # skip a stock whose broker intraday leverage < this (~not MIS)
    'block_reentry_after_manual_exit': ('bool', None, None),  # a manual exit blocks auto re-entry that day
    'fill_max_pct_daily_turnover': ('num', 0, 100),     # liquidity sanity: cap position vs daily turnover (0=off)
    # FYERS intraday-equity charge rates (defaults = published card; true-up against a contract note).
    'cost_brokerage_pct': ('num', 0, 5),
    'cost_brokerage_cap': ('num', 0, 1000),
    'cost_stt_sell_pct': ('num', 0, 5),
    'cost_exch_txn_pct': ('num', 0, 5),
    'cost_sebi_per_cr': ('num', 0, 10000),
    'cost_ipft_per_cr': ('num', 0, 10000),
    'cost_stamp_buy_pct': ('num', 0, 5),
    'cost_gst_pct': ('num', 0, 100),
}

# Of the map above, only these are honoured PER USER — read from each user's settings.data by the live
# order engine (server/order_engine.py). The rest are GLOBAL strategy/engine config, read from the shared
# config.json by the scanner engines (radar/engine.py, smc_engine.py, …); a per-user override of one would
# silently NO-OP (the shared engine never reads settings.data), so the per-user settings API/UI exposes
# and accepts ONLY this subset. The full EDITABLE_CONFIG still governs the GLOBAL config writer.
# The ONLY settings a user controls. Everything else is one shared strategy definition in config.json:
# a per-user copy of a strategy constant is how two people (or one person, months apart) end up running
# different, untested strategies without knowing it. Order here is the order the page shows them.
USER_SETTINGS = (
    'capital_inr',               # rupees the engine may size against
    'risk_pct',                  # % of capital lost if one trade hits its stop
    'smc_risk_pct',              # the same, for SMC trades (kept smaller: SMC has no proven edge)
    'daily_max_loss_pct',        # kill switch: flatten + stop for the day at this loss
    'max_concurrent_positions',  # open positions at once
    'max_broker_capital_pct',    # live only: share of the broker balance that may be blocked as margin
    'orb_exec_mode',             # manual | semi | auto
    'smc_exec_mode',             # manual | semi | auto
    'new_trade_cutoff',          # no new entries after this time
    'square_off_time',           # everything is closed at this time
    'trading_halted',            # manual stop switch
    'fyers_one_book',            # two-way sync: manage intraday trades placed directly in FYERS
    'fyers_opposite_stop_rule',  # two-way sync: is the user's own FYERS stop-loss order a position's stop? stop | entry
    'swing_share_pct',           # swing: share of the ONE account it aims to hold (%)
    'swing_exec_mode',           # swing: manual (off) | advise (manual) | semi | auto
)
USER_EDITABLE = frozenset(USER_SETTINGS)
# Settings that exist ONLY per user: the global (admin) config writer refuses them, so no config change can
# switch swing trading on - or give it a share of anyone's account - for users who never chose. server/swing_orders.py reads the
# mode only from the user's own saved settings (missing = manual).
USER_ONLY = frozenset({'swing_exec_mode', 'swing_share_pct'})
# Per-user state that is not strategy configuration (kept as-is in settings.data).
USER_STATE_KEYS = frozenset({'sim_speed', 'universe_index', 'session', 'opportunities'})


def user_settings(data: dict | None) -> dict:
    """What the engine may read from a user's stored settings: the USER_SETTINGS they chose, plus per-user
    state. Anything else in the row (strategy constants saved by older versions of the settings page) is
    ignored, so the engine falls back to config.json for it."""
    return {k: v for k, v in (data or {}).items()
            if (k in USER_EDITABLE and v not in (None, '')) or k in USER_STATE_KEYS}


class ControlError(Exception):
    pass


# FYERS squares intraday positions off by itself from 15:20, so the app's own square-off must come before it.
LATEST_SQUARE_OFF = '15:19'


def check_trading_times(effective: dict) -> None:
    """Refuse a new-trade cutoff later than the square-off time. `effective` is what would be in force after
    the change (the user's own values over config.json's). A cutoff after the square-off would let the engine
    open a position after everything was meant to be closed. Raises ControlError; missing values are not checked."""
    cutoff, square = effective.get('new_trade_cutoff'), effective.get('square_off_time')
    if not (isinstance(cutoff, str) and isinstance(square, str) and _TIME_RE.match(cutoff) and _TIME_RE.match(square)):
        return
    if cutoff > square:
        raise ControlError(f'new_trade_cutoff ({cutoff}) cannot be later than square_off_time ({square}): '
                           'no new trade is opened after everything is closed')


def validate_config_patch(patch: dict, allowed_keys=None) -> dict:
    """Validate + coerce a config patch. `allowed_keys` restricts WHICH keys may be set (the per-user
    settings path passes USER_EDITABLE, so a global-only key is REJECTED rather than silently no-op'd);
    the type metadata always comes from EDITABLE_CONFIG. Returns cleaned values; raises ControlError on
    unknown/protected key / wrong type / out-of-range. Shared by the global config writer and per-user
    settings."""
    allowed = allowed_keys if allowed_keys is not None else (set(EDITABLE_CONFIG) - USER_ONLY)
    cleaned = {}
    for key, value in patch.items():
        if key not in allowed or key not in EDITABLE_CONFIG:
            raise ControlError(f'Unknown or protected config field: {key}')
        kind, lo, hi = EDITABLE_CONFIG[key]
        if kind == 'time':
            if not isinstance(value, str) or not _TIME_RE.match(value):
                raise ControlError(f'{key} must be HH:MM (24h), got {value!r}')
            if key == 'square_off_time' and value > LATEST_SQUARE_OFF:
                raise ControlError(f'square_off_time cannot be later than {LATEST_SQUARE_OFF} (FYERS closes '
                                   f'intraday positions itself from 15:20), got {value!r}')
        elif kind == 'enum':
            choices = lo  # for enum, the 2nd slot holds the tuple of allowed values
            sval = str(value).upper()
            if sval not in choices:
                raise ControlError(f'{key} must be one of {", ".join(choices)}, got {value!r}')
            value = sval
        elif kind == 'choice':
            # Case-sensitive enum: the engines compare against lowercase literals, so (unlike 'enum')
            # the value is matched as-is rather than upper-cased.
            choices = lo  # 2nd slot holds the tuple of allowed values
            sval = str(value)
            if sval not in choices:
                raise ControlError(f'{key} must be one of {", ".join(choices)}, got {value!r}')
            value = sval
        elif kind == 'bool':
            # Accept the JSON booleans a UI sends and the strings a form posts, but nothing vaguer:
            # a typo must not quietly read as False and silently change the strategy.
            if isinstance(value, bool):
                pass
            elif str(value).strip().lower() in ('true', '1', 'yes', 'on'):
                value = True
            elif str(value).strip().lower() in ('false', '0', 'no', 'off'):
                value = False
            else:
                raise ControlError(f'{key} must be true or false, got {value!r}')
        else:
            try:
                num = int(value) if kind == 'int' else float(value)
            except (TypeError, ValueError):
                raise ControlError(f'{key} must be a {kind}, got {value!r}')
            if (lo is not None and num < lo) or (hi is not None and num > hi):
                raise ControlError(f'{key} must be between {lo} and {hi}, got {num}')
            value = num
        cleaned[key] = value
    return cleaned


class ControlCenter:
    def __init__(self, config_path: Optional[Path] = None, root: Optional[Path] = None,
                 demo: bool = False, sim: bool = False, env_extra: Optional[dict] = None):
        self.root = root or ROOT
        self.demo = demo   # cloud beta: run the simulated scanner, no FYERS credentials
        self.sim = sim     # per-user accelerated practice/testing feed (no FYERS, no login)
        self.env_extra = env_extra or {}   # per-user broker token + universe for the subprocess
        self.config_path = Path(config_path) if config_path else self.root / 'config.json'
        self.env_path = self.root / '.env'
        self.watchlist_path = self.root / 'data' / 'morning_rockstars.txt'
        self.universe_path = self.root / 'data' / 'nifty500.csv'
        self.selection_path = self.root / 'data' / 'today100.json'
        # Per-account FYERS API lock + per-scanner log. In the multi-tenant server these are made
        # owner-specific (see server.scanners) so concurrent brokers never collide on one lock/file.
        self.lock_path = self.root / 'data' / '.fyers_api_process.lock'
        self.scanner_out_path = self.root / 'data' / 'scanner.out'
        self.scanner_port = int(os.environ.get('RADAR_SCANNER_PORT', '8899'))
        self.pid_path = self.root / 'data' / f'.scanner_{self.scanner_port}.pid'
        self._proc: Optional[subprocess.Popen] = None
        self._started_at: Optional[float] = None
        self._last_conn_check: Optional[dict] = None

    # ---- config -----------------------------------------------------------
    def get_config(self) -> dict:
        return load_config(self.config_path)

    def editable_config(self) -> dict:
        cfg = self.get_config()
        return {k: cfg.get(k) for k in EDITABLE_CONFIG if k not in USER_ONLY}

    def update_config(self, patch: dict) -> dict:
        cfg = self.get_config()
        cfg.update(validate_config_patch(patch))
        if cfg.get('min_daily_atr_pct', 0) > cfg.get('max_daily_atr_pct', 0):
            raise ControlError('min_daily_atr_pct cannot exceed max_daily_atr_pct')
        if cfg.get('min_open_range_width_pct', 0) > cfg.get('max_open_range_width_pct', 0):
            raise ControlError('min_open_range_width_pct cannot exceed max_open_range_width_pct')
        check_trading_times(cfg)
        self.config_path.write_text(json.dumps(cfg, indent=2) + '\n', encoding='utf-8')
        return self.editable_config()

    # ---- watchlist --------------------------------------------------------
    def get_watchlist(self) -> dict:
        raw = []
        if self.watchlist_path.exists():
            for line in self.watchlist_path.read_text(encoding='utf-8-sig').splitlines():
                line = line.split('#', 1)[0]  # strip comments per line, like load_morning_pins
                for tok in line.replace(',', ' ').split():
                    tok = tok.strip()
                    if tok:
                        raw.append(tok)
        cfg = self.get_config()
        merged = load_morning_pins(cfg, self.watchlist_path)  # canonical NSE:...-EQ, deduped
        return {'symbols': raw, 'resolved': merged,
                'config_pins': list(cfg.get('morning_pins') or [])}

    def set_watchlist(self, symbols: list[str]) -> dict:
        clean, seen = [], set()
        for s in symbols:
            s = (s or '').strip()
            if not s:
                continue
            canonical = normalize_morning_symbol(s)  # raises SelectionError if invalid
            if canonical not in seen:
                seen.add(canonical)
                clean.append(s.upper())
        self.watchlist_path.parent.mkdir(parents=True, exist_ok=True)
        self.watchlist_path.write_text('\n'.join(clean) + ('\n' if clean else ''), encoding='utf-8')
        return self.get_watchlist()

    # ---- connection / login ----------------------------------------------
    def _read_env_value(self, key: str) -> str:
        if not self.env_path.exists():
            return ''
        for line in self.env_path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                if k.strip() == key:
                    return v.strip().strip('"').strip("'")
        return ''

    def _write_env_value(self, key: str, value: str) -> None:
        lines = self.env_path.read_text(encoding='utf-8').splitlines() if self.env_path.exists() else []
        out, found = [], False
        for line in lines:
            if line.strip().startswith(key + '='):
                out.append(f'{key}={value}'); found = True
            else:
                out.append(line)
        if not found:
            out.append(f'{key}={value}')
        self.env_path.write_text('\n'.join(out) + '\n', encoding='utf-8')
        try:
            self.env_path.chmod(0o600)
        except OSError:
            pass
        os.environ[key] = value

    # ---- telegram ----
    def telegram_status(self) -> dict:
        return {'bot_token_present': bool(self._read_env_value('TELEGRAM_BOT_TOKEN')),
                'chat_id': self._read_env_value('TELEGRAM_CHAT_ID')}

    def set_telegram(self, bot_token: str, chat_id: str) -> dict:
        bot_token, chat_id = (bot_token or '').strip(), (chat_id or '').strip()
        if bot_token:
            self._write_env_value('TELEGRAM_BOT_TOKEN', bot_token)
        if chat_id:
            self._write_env_value('TELEGRAM_CHAT_ID', chat_id)
        return self.telegram_status()

    def test_telegram(self) -> dict:
        from .notify import send_telegram, telegram_configured
        if not telegram_configured():
            return {'ok': False, 'message': 'Set bot token and chat id first.'}
        return send_telegram('✅ Rockstar Radar — Telegram alerts are connected. '
                             'Actionable signals (RETEST_READY etc.) will arrive here.')

    def connection_status(self) -> dict:
        app_id = self._read_env_value('FYERS_APP_ID')
        token = self._read_env_value('FYERS_ACCESS_TOKEN')
        redirect = self._read_env_value('FYERS_REDIRECT_URI')
        return {
            'app_configured': bool(app_id) and 'YOUR_' not in app_id,
            'app_id': app_id,
            'redirect_uri': redirect,
            'token_present': bool(token),
            'last_check': self._last_conn_check,
        }

    def auth_url(self) -> str:
        """Build the FYERS login URL and persist the one-time state (no printing)."""
        app_id, _secret, redirect = _login_creds()
        import secrets as _secrets
        state = _secrets.token_urlsafe(20)
        _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _STATE_PATH.write_text(state, encoding='utf-8')
        try:
            _STATE_PATH.chmod(0o600)
        except OSError:
            pass
        return _auth_url(app_id, redirect, state)

    def complete_login(self, response_url: str) -> dict:
        app_id, secret, redirect = _login_creds()
        if not response_url or not response_url.strip():
            raise ControlError('Missing redirect URL / auth code.')
        expected = _STATE_PATH.read_text(encoding='utf-8').strip() if _STATE_PATH.exists() else ''
        if not expected:
            raise ControlError('No pending login. Click "Connect FYERS" first.')
        auth_code = _extract_auth_code(response_url, expected)
        _exchange_and_save(app_id, secret, redirect, auth_code)
        try:
            _STATE_PATH.unlink()
        except OSError:
            pass
        return self.connection_status()

    def test_connection(self) -> dict:
        """Live one-symbol read-only quote check; caches the result."""
        from .fyers import ApiError, FyersAdapter
        try:
            cfg = self.get_config()
            adapter = FyersAdapter(cfg)
            data = adapter.request('quotes', {'symbols': 'NSE:SBIN-EQ'})
            ok = any(x.get('s') == 'ok' for x in data.get('d', []))
            result = {'ok': ok, 'message': 'Live market data reachable.' if ok
                      else 'Quote call returned no valid data.',
                      'at': now_ist().strftime('%Y-%m-%d %H:%M:%S')}
        except ApiError as e:
            result = {'ok': False, 'message': str(e)[:200],
                      'at': now_ist().strftime('%Y-%m-%d %H:%M:%S')}
        self._last_conn_check = result
        return result

    # ---- scanner lifecycle (subprocess) ----------------------------------
    def _pid_alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except (OSError, ProcessLookupError):
            return False
        # Guard against PID reuse: pid files live on a persisted volume and survive container
        # restarts, while PIDs reset each container — so a stale pid can collide with an unrelated
        # new process and falsely read as "running", leaving the scanner never started. Verify the
        # process really is a scanner. Linux-only (/proc); elsewhere fall back to the liveness check.
        try:
            cmdline = Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\x00', b' ')
        except (OSError, ValueError):
            return True  # no /proc (e.g. macOS dev) — can't verify, trust liveness
        if b'launch.py' not in cmdline:
            return False
        # Not just "a scanner" — THIS owner's scanner. A live scanner is launched with its own
        # per-owner selection file (`--selection .../today100_u<id>.json`), so requiring it stops one
        # owner's stale pid file from matching a DIFFERENT owner's live scanner after PID reuse (both
        # are `launch.py run`, different selection). Without this, a recycled pid belonging to another
        # user's scanner reads as "running", the scanner is never (re)started, and the feed is stuck
        # forever on "Scanner starting…". Sim/demo scanners carry no selection, so keep the weaker
        # check there (their pid files are per-mode and not cross-owner shared the same way).
        if not self.sim and not self.demo:
            return str(self.selection_path).encode() in cmdline
        return True

    def _read_pid(self) -> Optional[int]:
        if self.pid_path.exists():
            try:
                return int(self.pid_path.read_text().strip())
            except (ValueError, OSError):
                return None
        return None

    def _scanner_procs(self, proc_root: str = '/proc'):
        """(pid, port) for every LIVE (non-zombie) scanner process of THIS owner, identified by its
        per-owner selection file in the cmdline. Reliable across the new port a restart assigns and
        across container restarts — unlike the per-port pid file, which an orphaned old-port scanner
        slips past (it keeps running, holding its per-owner FYERS lock, and blocks the next start).
        Returns None when it can't scan (sim/demo carry no per-owner selection; non-Linux dev has no
        /proc), so callers fall back to the pid-file check."""
        if self.sim or self.demo:
            return None
        try:
            entries = os.listdir(proc_root)
        except OSError:
            return None
        sel = str(self.selection_path).encode()
        found = []
        for name in entries:
            if not name.isdigit():
                continue
            try:
                raw = Path(f'{proc_root}/{name}/cmdline').read_bytes()
            except (OSError, ValueError):
                continue
            if b'launch.py' not in raw or sel not in raw:
                continue
            try:   # a zombie is already dead and holds no lock — ignore it
                if Path(f'{proc_root}/{name}/stat').read_text().rsplit(')', 1)[1].split()[0] == 'Z':
                    continue
            except (OSError, IndexError):
                pass
            port, parts = 0, raw.split(b'\x00')
            for i, tok in enumerate(parts):
                if tok == b'--port' and i + 1 < len(parts):
                    try:
                        port = int(parts[i + 1])
                    except ValueError:
                        port = 0
            found.append((int(name), port))
        return found

    def _signal_procs(self, pids, sig) -> None:
        """Send `sig` to each pid's process group (fallback: the bare pid), swallowing the race where it
        already exited."""
        for pid in pids:
            try:
                os.killpg(os.getpgid(pid), sig)
            except (OSError, ProcessLookupError):
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass

    def scanner_status(self) -> dict:
        procs = self._scanner_procs()
        if procs is not None:
            # Authoritative: find our live scanner by its per-owner selection, independent of the port
            # (which changes on every restart). This stops a stale pid file from (a) hiding an orphan on
            # an old port and (b) reading "not running" and spawning a duplicate that just fails on the
            # lock. Align our port tracking to the real process so the web proxy hits the right port.
            if procs:
                pid, port = procs[0]
                if port:
                    self.scanner_port = port
                running = True
            else:
                pid, running = None, False
                if self.pid_path.exists():
                    try:
                        self.pid_path.unlink()
                    except OSError:
                        pass
        else:
            pid = self._read_pid()
            running = bool(pid and self._pid_alive(pid))
            if not running and self.pid_path.exists():
                try:
                    self.pid_path.unlink()
                except OSError:
                    pass
        uptime = int(time.time() - self._started_at) if (running and self._started_at) else None
        return {'running': running, 'pid': pid if running else None,
                'scanner_port': self.scanner_port, 'uptime_seconds': uptime}

    def start_scanner(self) -> dict:
        if self.scanner_status()['running']:
            raise ControlError('Scanner is already running.')
        command = 'sim' if self.sim else ('demo' if self.demo else 'run')
        if (not self.demo and not self.sim and not self.env_extra.get('FYERS_ACCESS_TOKEN')
                and not self.connection_status()['token_present']):
            raise ControlError('Connect FYERS (login) before starting the scanner.')
        self.pid_path.parent.mkdir(parents=True, exist_ok=True)
        self.scanner_out_path.parent.mkdir(parents=True, exist_ok=True)
        log = self.scanner_out_path.open('ab')
        env = {**os.environ, **{k: str(v) for k, v in self.env_extra.items() if v is not None}}
        cmd = [sys.executable, str(self.root / 'launch.py'), command, '--port', str(self.scanner_port)]
        if not self.demo and not self.sim:
            # Isolate this scanner's selection + API lock (per broker-owner in the server).
            cmd += ['--selection', str(self.selection_path), '--lock', str(self.lock_path)]
        proc = subprocess.Popen(
            cmd, cwd=str(self.root), stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True, env=env)
        self._proc = proc
        self._started_at = time.time()
        self.pid_path.write_text(str(proc.pid), encoding='utf-8')
        return self.scanner_status()

    def stop_scanner(self) -> dict:
        procs = self._scanner_procs()
        if procs is not None:
            # Kill EVERY scanner of ours (not only the tracked pid) — an orphan on an old port, or a
            # duplicate from a start race — and SIGKILL after SIGTERM so a hung one that ignores SIGTERM
            # still dies and frees its per-owner FYERS lock. The OS releases the lock on process death.
            pids = [p for p, _ in procs]
            self._signal_procs(pids, signal.SIGTERM)
            self._signal_procs(pids, signal.SIGKILL)
        else:
            pid = self._read_pid()
            if pid and self._pid_alive(pid):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except (OSError, ProcessLookupError):
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
        if self.pid_path.exists():
            try:
                self.pid_path.unlink()
            except OSError:
                pass
        self._proc = None
        self._started_at = None
        return {'running': False, 'pid': None,
                'scanner_port': self.scanner_port, 'uptime_seconds': None}

    def live_state(self) -> dict:
        """Proxy the scanner subprocess's /api/state; return offline marker if down."""
        if not self.scanner_status()['running']:
            return {'offline': True, 'reason': 'Scanner not running'}
        try:
            with urllib.request.urlopen(
                    f'http://127.0.0.1:{self.scanner_port}/api/state', timeout=3) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except (urllib.error.URLError, OSError, ValueError):
            return {'offline': True, 'reason': 'Scanner starting (preparing universe)…'}

    def replay_state(self, symbol: str) -> dict:
        """Proxy the scanner's per-symbol session replay (trade debugger)."""
        if not self.scanner_status()['running']:
            return {'offline': True, 'reason': 'Scanner not running'}
        url = (f'http://127.0.0.1:{self.scanner_port}/api/replay?symbol='
               + urllib.parse.quote(symbol, safe=''))
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {'offline': True, 'reason': 'That stock is not in this session\'s scan.'}
            return {'offline': True, 'reason': 'Replay is not available right now.'}
        except (urllib.error.URLError, OSError, ValueError):
            return {'offline': True, 'reason': 'Replay is not available right now.'}
