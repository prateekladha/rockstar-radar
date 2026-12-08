"""Order lifecycle engine — moves orders through pending -> open (filled) -> closed, automatically.

PAPER orders are simulated against the user's live feed: a working order fills when the market trades
through its entry, and a filled position auto-closes when price touches its stop or target.

LIVE orders are *synced* from the broker (read-only): we poll FYERS order status to detect fills /
cancels / rejections and position closure. We NEVER place an order here — the bracket stop/target the
user confirmed at placement executes on the broker; we only reflect it. Manual Close/Cancel (user
taps) are the only places a live order action is initiated, and those live in routers/trading.py.

Only `closed` orders (genuinely entered AND exited) count toward realised P&L.
"""
from __future__ import annotations
from datetime import datetime

from math import floor

from sqlalchemy.orm import Session

from . import scanners, watchpins, exit_engine
from .models import Order, User


def close_fields(side: str, fill: float, stop: float, exit_price: float, qty: int):
    """Realised ₹ and R, measured from the ACTUAL fill price (not the requested entry)."""
    direction = 1 if side == 'LONG' else -1
    pnl = round((exit_price - fill) * qty * direction, 2)
    rps = abs(fill - stop) if stop else 0
    result_r = round((exit_price - fill) * direction / rps, 2) if rps else None
    return pnl, result_r


def mark_closed(order: Order, exit_price: float, note: str | None = None,
                reason: str | None = None) -> None:
    """Close a paper/live order, accounting for any partial book. Realised ₹ = runner P&L + booked
    P&L; R is measured from the ORIGINAL stop (init_stop) over the full size, so a breakeven move
    doesn't erase the trade's risk denominator."""
    basis = order.fill_price if order.fill_price is not None else order.entry
    direction = 1 if order.side == 'LONG' else -1
    booked_qty = order.booked_qty or 0
    runner_qty = (order.qty or 0) - booked_qty
    runner_pnl = ((exit_price - basis) * runner_qty * direction) if basis is not None else 0.0
    total = round(runner_pnl + (order.booked_pnl or 0.0), 2)
    init_stop = order.init_stop or order.stop or basis
    rps = abs(basis - init_stop) if (basis and init_stop) else 0
    order.exit_price = exit_price
    order.status = 'closed'
    order.closed_at = datetime.utcnow()
    # gross (pre-cost) first — R is measured on the gross price edge (pure strategy signal).
    order.gross_pnl = total
    order.result_r = round(total / (rps * order.qty), 2) if (rps and order.qty) else None
    # Net paper P&L of modelled round-trip costs (brokerage + statutory). Live books real charges at
    # the broker, so we don't double-count there. docs/PAPER_LIVE_PARITY.md.
    cost = 0.0
    if order.mode == 'paper':
        try:
            from radar.utils import load_config
            from . import charges
            _cfg = load_config()
            if _cfg.get('paper_apply_charges', True):
                cost = charges.trade_charges(order.side, basis, exit_price, order.qty,
                                             charges.rates_from_config(_cfg)).get('total', 0.0)
        except Exception:
            cost = 0.0
    order.charges = round(cost, 2)
    order.pnl = round(total - cost, 2)
    if reason:
        order.exit_reason = reason
    if note:
        order.note = note


def _entry_triggered(order: Order, px: float) -> bool:
    """LIMIT entry (option B): fill ONLY when the market reaches the entry LEVEL from the correct side,
    at that level — never by chasing a price that has already run past it.

    A LONG (buy-limit) fills when the market is at or BELOW entry; a SHORT (sell-limit) at or ABOVE entry.
    This is what the real market does: you cannot buy below / sell above your limit, and once price has
    blown past the level you simply don't get the stale level — you cannot short at 1924 when the market
    is already 1919. If the level is never reached, the order rests unfilled (a missed entry — the honest
    outcome of a limit you didn't get), rather than chasing CMP."""
    if order.side == 'LONG':
        return px <= order.entry
    return px >= order.entry


def _exit_hit(order: Order, px: float):
    """(exit_price, reason) if the live price has hit the stop or target, else None."""
    if order.side == 'LONG':
        if order.stop and px <= order.stop:
            return order.stop, 'stop'
        if order.target and px >= order.target:
            return order.target, 'target'
    else:
        if order.stop and px >= order.stop:
            return order.stop, 'stop'
        if order.target and px <= order.target:
            return order.target, 'target'
    return None


def _exit_capped_at_stop(order: Order, px):
    """Clamp a close price so a paper position carrying a stop can never realise WORSE than that stop.

    A resting stop-loss fills at the stop (±slippage), not at a far-away later print. But the intraday
    stop pass only runs when the symbol has a live price in `_price_map`, and `_price_map` is EMPTY
    for any stretch the feed isn't `live` (own-broker token expiry / rate-limit / restart gap). During
    such a gap the stop is never evaluated, so without this clamp the session-end square-off would
    book the position at the 15:15 price — multiple R away (the MARUTI −₹9,950 / ~5R, exit≠stop, on
    2026-11-23). Clamping to the stop makes a skipped stop cost ~1R, the honest outcome of a resting
    SL. Only ever improves the fill (never worse), so it's safe on every close path.
    Returns (exit_price, clamped?)."""
    if order.stop is None or px is None:
        return px, False
    if order.side == 'LONG' and px < order.stop:
        return order.stop, True
    if order.side == 'SHORT' and px > order.stop:
        return order.stop, True
    return px, False


def _apply_slippage(price, side: str, bps, kind: str):
    """Worsen a paper fill by `bps` basis points — never improve it. Real market/stop fills slip
    against you; perfect fills are the single biggest reason paper beats live (docs/PAPER_LIVE_PARITY).
      kind='entry' : you cross the spread to get in  (LONG pays up, SHORT sells down).
      kind='exit'  : a market/stop exit             (LONG sells down, SHORT buys up).
      kind=None/other (e.g. a favourable LIMIT target): unchanged — a resting limit fills at its price.
    """
    try:
        b = float(bps or 0)
    except (TypeError, ValueError):
        b = 0.0
    if not price or b <= 0:
        return price
    f = b / 10000.0
    if kind == 'entry':
        return round(price * (1 + f), 2) if side == 'LONG' else round(price * (1 - f), 2)
    if kind == 'exit':
        return round(price * (1 - f), 2) if side == 'LONG' else round(price * (1 + f), 2)
    return price


def _fundable(margin_total, margin_avail, committed_margin: float) -> bool:
    """Can a new order needing `margin_total` be funded, given `margin_avail` (broker live balance)
    and `committed_margin` already reserved by this user's open/pending paper positions this session?
    Mirrors a broker margin-shortfall check. Unknown inputs -> not fundable (never trade on guesses)."""
    if margin_total is None or margin_avail is None:
        return False
    return (float(committed_margin or 0.0) + float(margin_total)) <= float(margin_avail)


def _intraday_leverage(notional, margin_total):
    """Implied INTRADAY leverage the broker is giving on this order (notional / margin). ~1x means the
    stock effectively gets no intraday margin benefit (a proxy for 'not really MIS-tradeable')."""
    if not notional or not margin_total:
        return None
    return round(float(notional) / float(margin_total), 3)


def _fy_symbol(sym: str) -> str:
    """Bare ticker or FYERS symbol -> canonical FYERS equity symbol (NSE:XXX-EQ) for API calls."""
    s = str(sym or '').strip()
    if s.startswith('NSE:'):
        return s
    return f'NSE:{watchpins.bare(s)}-EQ'


def _parity_ctx(db: Session, user: User, cfg: dict):
    """Per-user context shared by both auto strategies' pre-entry gates:
      - (app_id, token): the user's own-broker credentials for the real margin check;
      - committed: ₹ margin already reserved by their open/pending paper auto positions this session;
      - blocked_manual: bare symbols the user MANUALLY exited today (re-entry blocked so the bot
        doesn't fight the trader's override).
    Returns None when the margin gate is ON but we can't read the user's broker — the caller then
    skips all of that user's auto entries (we never trade on an unknown buying-power pool)."""
    from radar.utils import now_ist, IST
    from datetime import timezone as _tz
    app_id, token = None, None
    if bool(cfg.get('paper_margin_gate', True)):
        try:
            own = scanners._own_broker(db, user)
            if own and own.token_enc and scanners._token_is_fresh_today(own):
                from .crypto import decrypt
                token, app_id = (decrypt(own.token_enc) or None), own.app_id
        except Exception:
            token = None
        if not token:
            return None
    committed = sum((o.margin_used or 0.0) for o in db.query(Order).filter(
        Order.user_id == user.id, Order.source.in_(('auto', 'auto_smc')),
        Order.status.in_(('open', 'pending'))).all())
    blocked_manual: set[str] = set()
    if bool(cfg.get('block_reentry_after_manual_exit', True)):
        today = now_ist().date()
        for mo in db.query(Order).filter(
                Order.user_id == user.id, Order.source.in_(('auto', 'auto_smc')),
                Order.status == 'closed', Order.exit_reason == 'manual').all():
            if mo.closed_at and mo.closed_at.replace(tzinfo=_tz.utc).astimezone(IST).date() == today:
                blocked_manual.add(watchpins.bare(mo.symbol))
    return app_id, token, committed, blocked_manual


def _cap_qty(qty: int, entry: float, capital: float, cfg: dict) -> int:
    """Cap one position's NOTIONAL at `max_position_notional_mult` x capital. Risk-based sizing (qty =
    max_risk / per-share-risk) blows up when the stop is tight: a tiny per-share risk sizes to a huge
    notional that eats the whole margin budget and blocks other eligible stocks. Capping the notional
    keeps each position small enough that several fit. Default 1.0 (notional <= capital). 0 disables."""
    mult = float(cfg.get('max_position_notional_mult', 1.0) or 0)
    if mult > 0 and entry > 0 and capital > 0:
        return min(qty, int(capital * mult / entry))
    return qty


def _gate_entry(cfg: dict, *, app_id, token, side, fy_symbol, qty, entry, turnover_cr,
                committed: float, paper_capital: float | None = None, margin_cap: float | None = None):
    """All pre-placement parity gates for ONE candidate. Returns the ₹ margin to reserve for it
    (0.0 when the margin gate is off), or None to SKIP the entry.
    Gates: liquidity sanity (notional vs daily turnover), margin fundability, and the intraday-leverage
    floor (a ~1x stock gets no real MIS benefit). See docs/PAPER_LIVE_PARITY.md.

    Fundability is checked against `paper_capital` — the user's CONFIGURED paper capital — when given,
    not the real broker balance. Paper trading funds against your settings balance; the live broker
    balance is irrelevant to paper and is often ₹0 for a data/unfunded FYERS login, which would
    (wrongly) block every paper entry. The margin REQUIREMENT and the leverage still come from the real
    FYERS margin API, so sizing stays realistic — a position still can't exceed what the paper capital
    can margin. Falls back to the broker's available balance only when no paper_capital is supplied."""
    cap_pct = float(cfg.get('fill_max_pct_daily_turnover', 0) or 0)
    if cap_pct > 0 and turnover_cr and (qty * entry / 1e7) > cap_pct / 100.0 * float(turnover_cr):
        return None
    if not bool(cfg.get('paper_margin_gate', True)):
        return 0.0
    from . import broker_orders
    try:
        mg = broker_orders.fetch_order_margin(app_id, token, symbol=fy_symbol, qty=qty, side=side)
    except Exception:
        return None
    lev = _intraday_leverage(qty * entry, mg['margin_total'])
    if lev is not None and lev < float(cfg.get('intraday_leverage_floor', 1.0) or 1.0):
        return None
    avail = float(paper_capital) if paper_capital is not None else mg['margin_avail']
    if margin_cap is not None:   # point 3: cap CUMULATIVE margin blocked at pct% of broker funds (live)
        avail = min(avail, float(margin_cap))
    if not _fundable(mg['margin_total'], avail, committed):
        return None
    return mg['margin_total']


def _manage_open_paper(order: Order, px: float, cfg: dict, now_ist_dt) -> bool:
    """Adaptive management for an OPEN paper position (Phase 0 exit engine): breakeven@1R, partial
    book-half, and the velocity time-decay governor. Mutates `order` in place and may CLOSE it (the
    governor books remaining at market). Returns True if anything changed. Safe no-op for legacy
    orders with no captured init_stop."""
    if not order.init_stop or order.fill_price is None:
        return False
    side, fill = order.side, order.fill_price
    changed = False
    be_r = float(cfg.get('exit_breakeven_at_r', 1.0) or 0)
    part_frac = float(cfg.get('exit_partial_frac', 0.5) or 0)
    part_r = float(cfg.get('exit_partial_at_r', 1.0) or 0)

    # 1) Partial book-half at +part_r, and move the runner's stop to breakeven.
    if (part_frac > 0 and part_r > 0 and not order.booked_qty
            and exit_engine.reached_r(side, fill, order.init_stop, px, part_r)):
        bq = int(floor((order.qty or 0) * part_frac))
        if bq >= 1:
            direction = 1 if side == 'LONG' else -1
            order.booked_qty = bq
            order.booked_pnl = round((px - fill) * bq * direction, 2)
            order.stop = fill
            order.be_moved = 1
            changed = True

    # 2) Breakeven at +be_r (independent of partials, if not already moved).
    if be_r > 0 and not order.be_moved and exit_engine.reached_r(side, fill, order.init_stop, px, be_r):
        order.stop = fill
        order.be_moved = 1
        changed = True

    # 2b) TRAILING stop: once past +exit_trail_at_r, ratchet the stop to keep it exit_trail_dist_r x
    #     (initial risk) behind the best price — so a winner locks in gains instead of giving them all
    #     back (the lever for a low-win-rate system, esp. runner trades with no fixed target). Never
    #     moves against the position.
    trail_at = float(cfg.get('exit_trail_at_r', 0) or 0)   # default OFF: trailing hurt in backtest
    trail_dist = float(cfg.get('exit_trail_dist_r', 1.0) or 0)
    risk = abs(fill - order.init_stop)
    if trail_at > 0 and trail_dist > 0 and risk > 0 \
            and exit_engine.reached_r(side, fill, order.init_stop, px, trail_at):
        if side == 'LONG':
            new_stop = px - trail_dist * risk
            if order.stop is None or new_stop > order.stop:
                order.stop, changed = new_stop, True
        else:
            new_stop = px + trail_dist * risk
            if order.stop is None or new_stop < order.stop:
                order.stop, changed = new_stop, True

    # 3) Velocity governor: book the remaining at market when the far target is out of reach in the
    #    time left before the management cutoff (the APL Apollo rule).
    if bool(cfg.get('exit_velocity_governor', True)) and now_ist_dt is not None and order.filled_at:
        elapsed_min = (datetime.utcnow() - order.filled_at).total_seconds() / 60.0
        if exit_engine.velocity_exit(side, fill, px, order.target, elapsed_min, now_ist_dt,
                                     str(cfg.get('exit_mgmt_cutoff', '15:00')),
                                     float(cfg.get('exit_velocity_slack', 1.5) or 1.5),
                                     rps=abs(fill - (order.init_stop or order.stop or fill)),
                                     min_r=float(cfg.get('velocity_min_r', 0) or 0)):
            mark_closed(order, _apply_slippage(px, side, cfg.get('paper_slippage_bps', 0), 'exit'),
                        reason='velocity')
            return True
    return changed


def process_paper(order: Order, px: float, cfg: dict | None = None, now_ist_dt=None) -> bool:
    """Advance one paper order against the latest price. Returns True if it changed."""
    if px is None:
        return False
    slip = (cfg or {}).get('paper_slippage_bps', 0)
    if order.status == 'pending':
        if _entry_triggered(order, px):
            order.status = 'open'
            # A resting LIMIT fills AT its price (or better) — you don't cross the spread to get in — so
            # the fill is the entry level, with no adverse entry slippage. (Exit/stop slippage still
            # applies, since those are market-ish fills.)
            order.fill_price = order.entry
            order.filled_at = datetime.utcnow()
            if order.init_stop is None:
                order.init_stop = order.stop   # capture the ORIGINAL stop for 1R math
            return True
        return False
    if order.status == 'open':
        changed = _manage_open_paper(order, px, cfg or {}, now_ist_dt)
        if order.status == 'closed':   # governor already booked it
            return True
        hit = _exit_hit(order, px)     # stop (maybe breakeven now) / target
        if hit:
            exit_price, reason = hit
            if reason == 'stop':       # a stop fills through the level (market-ish); a limit target doesn't
                exit_price = _apply_slippage(exit_price, order.side, slip, 'exit')
            mark_closed(order, exit_price, reason=reason)
            return True
        return changed
    return False


def _price_map(db: Session, user: User) -> dict:
    """{bare symbol -> last price} from the user's effective live feed (own, else shared)."""
    try:
        st = scanners.radar_state(db, user)
    except Exception:
        return {}
    if st.get('data_mode') != 'live':
        return {}
    out = {}
    for r in (st.get('all') or []):
        sym, px = r.get('symbol'), r.get('price')
        if sym and px:
            out[watchpins.bare(sym)] = px
    return out


def _trades_today(db: Session, user_id: int, sym: str, today: str) -> int:
    """Count of auto trades for this symbol ENTERED today (any direction, both auto sources).

    Replaces the old one-per-symbol/day guard. The re-entry model allows multiple, BOTH-DIRECTION
    trades per symbol across the day up to `max_trades_per_symbol` (the trader scalps the swing —
    see docs §2.8). Concurrency is capped separately to 1 by the live held-position set at each call
    site, so this only limits total re-entries, not simultaneous stacking."""
    from datetime import timezone as _tz
    from radar.utils import IST
    rows = (db.query(Order).filter(Order.user_id == user_id, Order.symbol == sym,
                                   Order.source.in_(('auto', 'auto_smc')))
            .order_by(Order.created_at.desc()).limit(25).all())
    return sum(1 for o in rows if o.created_at and
               o.created_at.replace(tzinfo=_tz.utc).astimezone(IST).date().isoformat() == today)


def _entries_cut_off(sdata: dict, cfg: dict, *, sim: bool) -> bool:
    """True when new auto-trade ENTRIES should stop for the day: now (IST) is at/after the per-user
    `new_trade_cutoff` (default 14:30). A late entry has little runway before the square-off, so we
    simply stop opening fresh positions past this time. This gates ENTRIES only — open positions
    still take their reversal/stop/target exits and the end-of-session square-off. Sim is accelerated
    practice on an arbitrary wall clock, so the real-time cutoff never applies there."""
    if sim:
        return False
    from radar.utils import now_ist
    cutoff = str(sdata.get('new_trade_cutoff', cfg.get('new_trade_cutoff', '14:30')) or '14:30')
    return now_ist().strftime('%H:%M') >= cutoff


def _in_no_entry_window(sdata: dict, cfg: dict, *, sim: bool) -> bool:
    """True when now (IST) falls in the configured ORB midday no-entry window [start, end) and we should
    NOT open fresh ORB positions. Backtest (60d) showed the 12:00-13:00 hour is a dead zone for ORB
    breakouts (avg_r -0.39 at 12h; skipping it lifted total P&L +53.5k->+58.9k). Gates ENTRIES only —
    exits/square-off unaffected. Empty start/end disables it. Not applied in sim (accelerated clock)."""
    if sim:
        return False
    start = str(sdata.get('orb_no_entry_start', cfg.get('orb_no_entry_start', '')) or '')
    end = str(sdata.get('orb_no_entry_end', cfg.get('orb_no_entry_end', '')) or '')
    if not start or not end:
        return False
    from radar.utils import now_ist
    return start <= now_ist().strftime('%H:%M') < end


def _before_session_open(sdata: dict, cfg: dict, *, sim: bool) -> bool:
    """True when now (IST) is BEFORE the regular-session open (`open_range_start`, default 09:15). NSE
    runs a pre-open auction 09:00-09:15 with NO continuous trading, so any tick/LTP in that window is an
    indicative auction print, not a tradeable price. Gate ENTRIES on this so auto-trades never open on
    pre-open ticks. ORB is already immune (it waits for the opening range to form), but SMC's
    current-price OB-tap/sweep trigger has no opening-range floor of its own, so without this gate it
    fires on pre-open ticks (observed: SMC entries at 09:01-09:05 IST). Not applied in sim (accelerated
    wall clock). Exits/square-off are unaffected — this gates new entries only."""
    if sim:
        return False
    from radar.utils import now_ist
    open_hhmm = str(cfg.get('open_range_start', '09:15') or '09:15')
    return now_ist().strftime('%H:%M') < open_hhmm


def _hhmm_min(s, default: int) -> int:
    """'HH:MM' -> minutes since midnight; `default` on any parse failure."""
    try:
        h, m = str(s).split(':')
        return int(h) * 60 + int(m)
    except Exception:
        return default


def _reserve_amount(capital: float, frac: float, open_min: int, until_min: int,
                    now_min: int, demand_present: bool) -> float:
    """PURE (unit-tested + reused by the combined backtest): ₹ of capital held back for ORB so early SMC
    fills don't starve the later ORB retests. Decays LINEARLY from frac×capital at `open_min` to 0 at
    `until_min`, and is 0 when ORB has no pending demand (never idle capital on a quiet ORB day) or when
    now is outside [open_min, until_min). This is the only lever that works, because capital SMC has
    already committed at 09:15 can't be clawed back when an ORB retest appears at 09:30."""
    if capital <= 0 or frac <= 0 or not demand_present:
        return 0.0
    if now_min >= until_min or now_min < open_min:
        return 0.0
    span = until_min - open_min
    decay = 1.0 if span <= 0 else max(0.0, min(1.0, (until_min - now_min) / span))
    return capital * frac * decay


def _orb_reserve_for_smc(sdata: dict, cfg: dict, capital: float, now_hhmm: str,
                         orb_demand_present: bool) -> float:
    """Live wrapper over `_reserve_amount`: ₹ reserved for ORB right now, read from config/settings.
    0 unless `orb_capital_reserve` is on (default OFF — backtest-gated before enabling)."""
    if not bool(sdata.get('orb_capital_reserve', cfg.get('orb_capital_reserve', False))):
        return 0.0
    frac = float(sdata.get('orb_reserve_frac', cfg.get('orb_reserve_frac', 0.5)) or 0.0)
    open_min = _hhmm_min(cfg.get('open_range_start', '09:15'), 9 * 60 + 15)
    until_min = _hhmm_min(sdata.get('orb_reserve_until', cfg.get('orb_reserve_until', '11:00')), 11 * 60)
    return _reserve_amount(capital, frac, open_min, until_min, _hhmm_min(now_hhmm, 0), orb_demand_present)


def _split_on(sdata: dict, cfg: dict) -> bool:
    """Per-strategy capital split active? Supersedes the wall-clock orb_capital_reserve when on."""
    return bool(sdata.get('capital_split_enabled', cfg.get('capital_split_enabled', False)))


def _strategy_budget(sdata: dict, cfg: dict, capital: float, source: str) -> float:
    """PURE (unit-tested): the buying-power budget (₹) for ONE strategy under the capital split. A fixed
    share of capital that NEVER expires — so neither strategy can starve the other of margin (the failure
    the wall-clock reserve couldn't prevent once ORB was delayed past orb_reserve_until). ORB = source
    'auto' gets orb_capital_frac; SMC = 'auto_smc' gets the rest. Split off -> full capital (legacy)."""
    if not _split_on(sdata, cfg):
        return capital
    frac = float(sdata.get('orb_capital_frac', cfg.get('orb_capital_frac', 0.5)) or 0.0)
    frac = min(max(frac, 0.0), 1.0)
    return capital * (frac if source == 'auto' else (1.0 - frac))


def _committed_for(db: Session, user: User, source: str) -> float:
    """₹ margin reserved by this user's open/pending paper positions of ONE strategy (source 'auto' =
    ORB, 'auto_smc' = SMC) — the per-strategy committed the split funds against, so SMC's open book
    doesn't count against ORB's budget and vice-versa."""
    return sum((o.margin_used or 0.0) for o in db.query(Order).filter(
        Order.user_id == user.id, Order.source == source,
        Order.status.in_(('open', 'pending'))).all())


def _split_budgets(sdata: dict, cfg: dict, capital: float, orb_committed: float,
                   smc_committed: float, orb_demand: bool, smc_demand: bool = True):
    """PURE (unit-tested): SYMMETRIC DEMAND-AWARE per-strategy budgets -> (orb_budget, smc_budget).

    Each strategy gets its FLOOR (ORB = orb_capital_frac × capital, SMC = the rest) while the OTHER has
    live demand; when the other side is quiet, it may use the other's idle share on top — so no capital
    sits idle in EITHER direction (no-ORB day: SMC uses it all; no-SMC day: ORB uses it all). Every
    budget is capped by what the other side leaves free (`capital − other_committed`), so a borrowed
    idle share can never force an over-commit of total buying power; a floor is restored as the other
    strategy's positions close. Residual risk: a LATE setup finding the other already in the idle share
    — both strategies' demand is front-loaded, so that window is small."""
    frac = float(sdata.get('orb_capital_frac', cfg.get('orb_capital_frac', 0.5)) or 0.0)
    frac = min(max(frac, 0.0), 1.0)
    orb_free = capital - smc_committed          # ORB can never commit past what SMC leaves free
    smc_free = capital - orb_committed
    orb_budget = max(0.0, min(capital * frac, orb_free) if smc_demand else orb_free)
    smc_budget = max(0.0, min(capital * (1.0 - frac), smc_free) if orb_demand else smc_free)
    return orb_budget, smc_budget


def _smc_dyn_target(opp: dict, side: str, ref: float):
    """Current nearest OPPOSING liquidity target for a held SMC position — the symbol's live trade-plan
    target when one exists, else the nearest strong/weak liquidity level in the trade direction. Used by
    the live SMC dynamic-target (symmetric). None when no level sits in profit."""
    pl = (opp.get('trade') or {})
    if pl.get('target'):
        return pl['target']
    if side == 'LONG':
        cands = [c for c in (opp.get('strong_high'), opp.get('weak_high')) if c and c > ref * 1.001]
        return min(cands) if cands else None
    cands = [c for c in (opp.get('strong_low'), opp.get('weak_low')) if c and c < ref * 0.999]
    return max(cands) if cands else None


def _floor_dyn_target(ref: float, stop: float, side: str, nt: float, min_rr: float) -> float:
    """Cap a dynamic re-aimed target so reward:risk (from `ref`, against the STRUCTURAL stop) stays
    >= `min_rr`. The dynamic-target feature pulls the target toward the nearest opposing liquidity, but
    left the structural stop untouched — so a wide stop + a near liquidity level could manufacture a
    sub-1 RR position (live: NATIONALUM SHORT entry 304.8 / stop 310.13 / target pulled to 303.2 = 0.30
    RR). This keeps the stop (never tighten a structural stop into a noise stop-out) and only refuses to
    aim NEARER than the min_rr distance. Returns `nt` unchanged when min_rr<=0 or risk is unknown."""
    risk = abs(ref - stop)
    if not risk or min_rr <= 0:
        return nt
    if side == 'SHORT':
        return min(nt, ref - min_rr * risk)   # target must sit >= min_rr*risk BELOW ref
    return max(nt, ref + min_rr * risk)        # LONG: >= min_rr*risk ABOVE ref


def _ist_date(dt):
    """IST calendar date of a (naive-UTC) timestamp, or None."""
    from datetime import timezone as _tz
    from radar.utils import IST
    return dt.replace(tzinfo=_tz.utc).astimezone(IST).date() if dt else None


def _account_decision(*, halted, day_pnl, capital, loss_pct, open_count, max_concurrent,
                      opened_today, max_trades, recent_pnls, pause_after):
    """PURE account-level safety decision (unit-tested without a DB). Returns (block, reason, flatten).
    Every limit is OFF at 0/False. flatten=True ONLY on a daily-loss breach (auto-protect); the others just
    stop NEW entries. First breach wins."""
    if halted:
        return True, 'trading halted (manual kill switch)', False
    if loss_pct > 0 and capital > 0 and day_pnl <= -(loss_pct / 100.0) * capital:
        return True, f'daily loss limit hit ({loss_pct:g}% of capital)', True
    if max_concurrent > 0 and open_count >= max_concurrent:
        return True, f'max concurrent positions ({max_concurrent})', False
    if max_trades > 0 and opened_today >= max_trades:
        return True, f'max trades/day ({max_trades})', False
    if pause_after > 0 and len(recent_pnls) >= pause_after and all(p <= 0 for p in recent_pnls[-pause_after:]):
        return True, f'{pause_after} consecutive losers — paused', False
    return False, '', False


def _day_pnl(db: Session, user: User, pm: dict) -> float:
    """Today's net P&L (realised closed-today + open mark-to-market) for the kill-switch. Paper+live."""
    from radar.utils import now_ist
    today = now_ist().date()
    total = 0.0
    for o in db.query(Order).filter(Order.user_id == user.id,
                                    Order.status.in_(('closed', 'open'))).all():
        if o.status == 'closed':
            if _ist_date(o.closed_at) == today:
                total += (o.pnl or 0.0)
        else:
            px = pm.get(watchpins.bare(o.symbol))
            ref = o.fill_price if o.fill_price is not None else o.entry
            if px and ref:
                total += (px - ref) * (o.qty or 0) * (1 if o.side == 'LONG' else -1)
    return total


def _realized_today(db: Session, user: User) -> float:
    """Today's REALISED auto P&L (closed-today auto/auto_smc orders only — no open mark-to-market).
    Paper-capital realism input for `_effective_capital`."""
    from radar.utils import now_ist
    today = now_ist().date()
    return sum((o.pnl or 0.0) for o in db.query(Order).filter(
        Order.user_id == user.id, Order.source.in_(('auto', 'auto_smc')), Order.status == 'closed').all()
        if _ist_date(o.closed_at) == today)


def _effective_capital(db: Session, user: User, base: float, sdata: dict, cfg: dict) -> float:
    """PAPER realism: effective trading capital = configured capital + today's realised auto P&L, so
    per-trade risk sizing and the per-strategy split track booked gains/losses the way a real broker's
    margin does (lose → size down, win → size up) instead of always using a flat figure. Gated by
    `paper_capital_includes_realized` (default ON). NOT used for the kill-switch loss-% baseline — that
    stays on the configured capital, or the day-P&L threshold would double-count. Floored at 0."""
    if not bool(sdata.get('paper_capital_includes_realized',
                          cfg.get('paper_capital_includes_realized', True))):
        return base
    return max(0.0, base + _realized_today(db, user))


def _live_margin_cap(u: User, sdata: dict, cfg: dict, app_id, token) -> float | None:
    """Point-3 cap (MARGIN-BLOCKED semantics, per the user): for a LIVE user, the TOTAL broker margin
    blocked across their live auto positions must stay within `max_broker_capital_pct`% of the broker's
    ACTUAL available funds. Returns that ₹ ceiling, or None (no cap) for paper / 100% / unreadable funds
    (the per-order margin gate still bounds exposure). Threaded into _gate_entry, which refuses an entry
    once `committed + its margin` would exceed this — so it caps cumulative margin, not risk sizing."""
    if getattr(u, 'trading_mode', 'paper') != 'live' or not (app_id and token):
        return None
    pct = float(sdata.get('max_broker_capital_pct', cfg.get('max_broker_capital_pct', 100)) or 100)
    if pct >= 100:
        return None
    try:
        from . import broker_orders
        return max(0.0, float(broker_orders.fetch_funds(app_id, token)) * pct / 100.0)
    except Exception:
        return None


def _exec_mode(u: User, sdata: dict, cfg: dict, strat: str) -> str:
    """Per-strategy execution mode: 'manual' (engine doesn't auto-trade it — you place it), 'semi' (engine
    prepares the order as awaiting_confirm; you tap Confirm), or 'auto' (engine fires). The user's EXPLICIT
    per-strategy setting wins; when unset it falls back to the user's LEGACY auto flag (auto_paper_trade,
    AND auto_trade_smc for SMC) so existing users keep their exact behaviour now that auto_paper_trade is
    no longer the master gate. (There is no config default for the modes, so this fallback governs.)"""
    key = 'orb_exec_mode' if strat == 'orb' else 'smc_exec_mode'
    m = sdata.get(key, cfg.get(key))
    if m in ('manual', 'semi', 'auto'):
        return m
    auto = bool(getattr(u, 'auto_paper_trade', 0))
    if strat == 'smc':
        auto = auto and bool(sdata.get('auto_trade_smc', cfg.get('auto_trade_smc', True)))
    return 'auto' if auto else 'manual'


def _place_auto_order(db: Session, u: User, *, symbol, side, qty, entry, stop, target, order_type,
                      source, margin_used, note, sdata, cfg, app_id=None, token=None, exec_mode='auto'):
    """The ONE bridge from an auto signal to an order. By exec_mode:
      * 'auto' — fire now: a REAL FYERS order when the user opted into live auto AND has a live broker with
        a fresh token; else a PAPER (simulated) order. Paper behaviour is byte-for-byte unchanged.
      * 'semi' — create the order as `awaiting_confirm` and DO NOT hit the broker (or the paper fill) until
        the user taps Confirm (see /api/orders/<id>/confirm). The live/paper nature is still decided here.
    SAFETY (real money): B1 — a LIVE order (fired now, or on later confirm) REQUIRES a protective stop; a
    no-stop live order is refused. The row is added+flushed before the broker call so the broker id is
    recorded on it (the reconciliation anchor). Returns the Order; a live rejection marks status='rejected'.
    LIVE vs paper is decided solely by the user's own `trading_mode` (the existing paper|live switch) —
    there is no separate opt-in flag."""
    live = (getattr(u, 'trading_mode', 'paper') == 'live'
            and bool(app_id) and bool(token) and not u.sim_enabled)
    if live and not stop:
        return None   # B1: never place a live order without a protective stop
    semi = (exec_mode == 'semi')
    o = Order(user_id=u.id, symbol=symbol, side=side, qty=qty, entry=entry, stop=stop, target=target,
              status=('awaiting_confirm' if semi else 'pending'), order_type=order_type,
              mode=('live' if live else 'paper'), sim=1 if u.sim_enabled else 0, source=source,
              margin_used=margin_used, note=note)
    db.add(o)
    if live and not semi:   # semi waits for the user's Confirm before the broker call
        from .broker_orders import place_live_order, OrderError
        db.flush()
        try:
            o.broker_order_id = place_live_order(app_id, token, symbol=_fy_symbol(symbol), side=side,
                                                 qty=qty, entry=entry, stop=stop, target=target,
                                                 order_type=order_type, bracket=False,  # B1: app-managed legs on fill
                                                 order_tag=f'rr{o.id}')                  # B4: orphan-reconcile key
            o.note = (note + f' [LIVE {o.broker_order_id}]')[:255]
        except OrderError as e:
            o.status = 'rejected'
            o.note = (note + f' [LIVE REJECTED: {str(e)[:80]}]')[:255]
    elif semi:   # #1: ping the user on Telegram that a signal is waiting for their Confirm (best-effort)
        try:
            from . import notifications
            notifications.notify_awaiting_confirm(
                db, u, symbol=watchpins.bare(symbol), side=side, qty=qty, entry=entry, stop=stop,
                target=target, strategy=('SMC' if source == 'auto_smc' else 'ORB'))
        except Exception:
            pass
    return o


def _account_gate(db: Session, user: User, sdata: dict, cfg: dict, capital: float, pm: dict):
    """Gather account state from the DB and apply `_account_decision`. Returns (block, reason, flatten)."""
    from radar.utils import now_ist

    def g(k, d=0):
        return sdata.get(k, cfg.get(k, d))
    today = now_ist().date()
    auto_src = ('auto', 'auto_smc')
    open_orders = db.query(Order).filter(Order.user_id == user.id, Order.source.in_(auto_src),
                                         Order.status == 'open').all()
    opened_today = sum(1 for o in db.query(Order).filter(Order.user_id == user.id,
                       Order.source.in_(auto_src)).all() if _ist_date(o.created_at) == today)
    closed_today = sorted((o for o in db.query(Order).filter(Order.user_id == user.id,
                           Order.source.in_(auto_src), Order.status == 'closed').all()
                           if _ist_date(o.closed_at) == today and o.pnl is not None),
                          key=lambda o: o.closed_at)
    loss_pct = float(g('daily_max_loss_pct', 0) or 0)
    return _account_decision(
        halted=bool(g('trading_halted', False)),
        day_pnl=_day_pnl(db, user, pm) if loss_pct > 0 else 0.0,
        capital=capital or 0.0, loss_pct=loss_pct,
        open_count=len(open_orders), max_concurrent=int(g('max_concurrent_positions', 0) or 0),
        opened_today=opened_today, max_trades=int(g('max_trades_per_day', 0) or 0),
        recent_pnls=[o.pnl or 0.0 for o in closed_today], pause_after=int(g('consecutive_loss_pause', 0) or 0))


def _flatten_user_live(db: Session, user: User, reason: str) -> int:
    """B3: close all open LIVE auto positions + cancel working LIVE orders for a user AT THE BROKER on a
    kill-switch breach (daily loss). Best-effort per order: a broker failure is noted and the kill-switch
    still blocks new entries. Realised P&L is reconciled from the broker by _sync_live."""
    from .broker_orders import square_off_live, cancel_live_order, OrderError
    from .crypto import decrypt
    rows = (db.query(Order).filter(Order.user_id == user.id, Order.source.in_(('auto', 'auto_smc')),
                                   Order.status.in_(('open', 'pending')), Order.mode == 'live').all())
    if not rows:
        return 0
    try:
        own = scanners._own_broker(db, user)
        app_id = own.app_id if own else None
        token = (decrypt(own.token_enc) if (own and own.token_enc
                 and scanners._token_is_fresh_today(own)) else None)
    except Exception:
        app_id = token = None
    n = 0
    for o in rows:
        try:
            if not (app_id and token):
                raise OrderError('no fresh broker token for live flatten')
            if o.status == 'pending':
                if o.broker_order_id:
                    cancel_live_order(app_id, token, o.broker_order_id)
                o.status = 'cancelled'
            else:
                square_off_live(app_id, token, symbol=_fy_symbol(o.symbol), side=o.side, qty=o.qty)
                for bid in (o.stop_order_id, o.target_order_id):   # cancel orphaned B1 legs
                    if bid:
                        try:
                            cancel_live_order(app_id, token, bid)
                        except OrderError:
                            pass
                o.status = 'closed'
            o.closed_at = datetime.utcnow()
            o.note = (f'Kill-switch flatten (LIVE): {reason}')[:255]
            n += 1
        except OrderError as e:
            o.note = ((o.note or '') + f' [KILL-SWITCH LIVE FLATTEN FAILED: {str(e)[:50]}]')[:255]
    return n


def _flatten_user_auto(db: Session, user: User, pm: dict, cfg: dict, reason: str) -> int:
    """Kill-switch flatten: market-close all open auto positions for a user + cancel their pending — PAPER
    simulated here, LIVE closed at the broker via _flatten_user_live (B3)."""
    slip = cfg.get('paper_slippage_bps', 0)
    n = 0
    for o in db.query(Order).filter(Order.user_id == user.id, Order.source.in_(('auto', 'auto_smc')),
                                    Order.status.in_(('open', 'pending')), Order.mode == 'paper').all():
        if o.status == 'pending':
            o.status, o.closed_at = 'cancelled', datetime.utcnow()
            o.note = f'Kill-switch: {reason}'
        else:
            px = pm.get(watchpins.bare(o.symbol)) or o.target or o.fill_price or o.entry
            px = _apply_slippage(px, o.side, slip, 'exit')
            px, _ = _exit_capped_at_stop(o, px)
            mark_closed(o, px, note=f'Kill-switch flatten: {reason}', reason='killswitch')
        n += 1
    n += _flatten_user_live(db, user, reason)   # B3: close LIVE positions at the broker too
    return n


def _auto_trade(db: Session) -> int:
    """Per-user auto PAPER trading (admin-enabled). For each user with it on, drive trades off their
    live feed with no delay:
      - ENTER on a fresh opportunity (one entry per symbol/day), sized by their risk, at the signal
        status the user chose: RETEST_READY (default, double-confirmed) or CONFIRMED (the earlier,
        aggressive trigger — fires on the breakout itself, validated + fresh only).
      - EXIT an open position the moment an opposite (reversal) signal appears on the same stock —
        the 'exit opportunity'. (Stop/target exits are handled by process_paper the same tick; the
        session-end square-off is the final safety net.)
    Race-safe: a position closed here is marked 'closed' and skipped by the stop/target pass. Paper
    only — no real money. Returns the number of entries + exits made."""
    from radar.utils import load_config, now_ist
    users = db.query(User).all()   # auto is gated per-strategy by exec_mode (manual=skip) + trading_mode
    if not users:
        return 0
    cfg = load_config()
    today = now_ist().date().isoformat()
    # How long a CONFIRMED breakout stays "fresh" enough to enter (mirrors the 5-min retest aging
    # the engine applies to RETEST_READY). Guards against backfilling an entry on a CONFIRMED that
    # has sat on the radar for hours at a stale price when auto-trade is (re)enabled mid-session.
    try:
        fresh_sec = int(cfg.get('auto_trade_fresh_seconds', 300) or 300)
    except (TypeError, ValueError):
        fresh_sec = 300
    changed = 0
    for u in users:
        try:
            st = scanners.radar_state(db, u)
        except Exception:
            continue
        if st.get('data_mode') != 'live':
            continue
        # Once a one-pass sim session has ended, the state is frozen — don't keep re-entering a symbol
        # that's stuck in RETEST_READY. (Exits are moot too: no new opposite signals appear; the
        # session-end square-off closes anything still open.)
        sim_closed = bool(u.sim_enabled and st.get('session_closed'))
        rows = st.get('all') or []
        price_map = {watchpins.bare(r['symbol']): r.get('price') for r in rows if r.get('symbol')}
        open_auto = {watchpins.bare(o.symbol): o for o in db.query(Order)
                     .filter_by(user_id=u.id, source='auto', status='open').all()}
        pending_auto = {watchpins.bare(o.symbol) for o in db.query(Order)
                        .filter(Order.user_id == u.id, Order.source == 'auto',
                                Order.status.in_(('pending', 'awaiting_confirm'))).all()}
        sdata = (u.settings.data if u.settings else {}) or {}
        orb_mode = _exec_mode(u, sdata, cfg, 'orb')
        if orb_mode == 'manual':
            continue   # user trades ORB manually — the engine doesn't generate ORB orders
        entries_off = (_entries_cut_off(sdata, cfg, sim=bool(u.sim_enabled))
                       or _before_session_open(sdata, cfg, sim=bool(u.sim_enabled))
                       or _in_no_entry_window(sdata, cfg, sim=bool(u.sim_enabled)))
        capital = float(sdata.get('capital_inr', cfg.get('capital_inr', 0)) or 0)
        risk_pct = float(sdata.get('risk_pct', cfg.get('risk_pct', 0)) or 0)
        capital_eff = _effective_capital(db, u, capital, sdata, cfg)   # paper: + today's realised P&L
        max_risk = capital_eff * risk_pct / 100 if (capital_eff and risk_pct) else 0
        # Which signal status this user wants to auto-enter on. RETEST_READY (default) = the safer
        # double-confirmation; CONFIRMED = the aggressive, earlier trigger (fires on the breakout
        # itself, so stocks that never retest still trade).
        trigger = str(sdata.get('auto_trade_trigger',
                      cfg.get('auto_trade_trigger', 'RETEST_READY')) or 'RETEST_READY').upper()
        if trigger not in ('RETEST_READY', 'CONFIRMED'):
            trigger = 'RETEST_READY'
        # Parity gates (real-money replica). Sim is accelerated practice — real buying power is
        # irrelevant there, so it bypasses the margin gate and keeps flowing.
        if u.sim_enabled:
            app_id = token = None
            committed, blocked_manual, gate_on = 0.0, set(), False
        else:
            ctx = _parity_ctx(db, u, cfg)
            if ctx is None:
                continue   # margin gate on but can't read broker -> skip this user's real auto entries
            app_id, token, committed, blocked_manual = ctx
            gate_on = True
        margin_cap = _live_margin_cap(u, sdata, cfg, app_id, token)   # point 3: cap cumulative margin blocked (live)
        # Don't re-enter a symbol that already took a STOP (~ -1R) today — the GROWW case: ORB entered,
        # stopped out, then re-entered the SAME setup (identical 225.6->226.17) and stopped again, two
        # -1.25R losers. Mirrors the SMC block (smc_block_reentry_after_stop). Config-gated (default on).
        # Sim re-enters freely so trades keep flowing while watching.
        stopped_today: set[str] = set()
        if not u.sim_enabled and bool(cfg.get('orb_block_reentry_after_stop', True)):
            for so in (db.query(Order)
                       .filter(Order.user_id == u.id, Order.source.in_(('auto', 'auto_smc')),
                               Order.status == 'closed').all()):
                if (so.result_r is not None and so.result_r <= -0.9
                        and so.closed_at and so.closed_at.date() == now_ist().date()):
                    stopped_today.add(watchpins.bare(so.symbol))
        # Account-level safety net (kill-switch + portfolio caps). On a daily-loss breach, flatten first;
        # then block all NEW entries for this user. All knobs default off.
        blocked, block_reason, flatten = _account_gate(db, u, sdata, cfg, capital, price_map)
        if flatten and not u.sim_enabled:
            changed += _flatten_user_auto(db, u, price_map, cfg, block_reason)
        if blocked:
            continue
        # Per-strategy capital split: ORB funds against its OWN share of capital + its OWN committed
        # margin, so a capital-hungry SMC book can't starve ORB (the exact failure we hit — SMC at 100%
        # of buying power, ORB locked out). `committed` from _parity_ctx is the shared total; reseed it
        # to ORB-only when the split is on. Per-trade risk sizing stays on TOTAL capital (unchanged).
        cap_eff = capital_eff
        if gate_on and _split_on(sdata, cfg):
            committed = _committed_for(db, u, 'auto')
            try:   # symmetric release: if SMC has no live setups, ORB may use SMC's idle share too
                smc_demand = bool((scanners.smc_state(db, u) or {}).get('opportunities'))
            except Exception:
                smc_demand = True   # unknown -> assume SMC active (ORB keeps only its floor; never over-commit)
            cap_eff, _ = _split_budgets(sdata, cfg, capital_eff, committed,
                                        _committed_for(db, u, 'auto_smc'),
                                        orb_demand=True, smc_demand=smc_demand)
        for r in rows:
            state = r.get('state')
            if trigger == 'CONFIRMED':
                # Enter on the breakout confirmation OR a later retest, whichever comes first
                # (one entry per symbol/day still prevents a double). A CONFIRMED entry must be
                # REST-validated (never a provisional WS signal the engine may retract) and still
                # fresh — otherwise we'd open on a stale breakout at a stale price.
                if state not in ('CONFIRMED', 'RETEST_READY'):
                    continue
                if state == 'CONFIRMED':
                    if r.get('provisional'):
                        continue
                    age = r.get('signal_age_sec')
                    if age is None or age > fresh_sec:
                        continue
            else:
                if state != 'RETEST_READY':
                    continue
            side = r.get('side')
            sym = watchpins.bare(r.get('symbol') or '')
            entry, stop, target = r.get('entry'), r.get('stop'), r.get('target')
            if not sym or side not in ('LONG', 'SHORT') or not entry or not stop:
                continue
            pos = open_auto.get(sym)
            if pos is not None:
                # Existing position + a new signal on the same stock. Opposite side = reversal/exit
                # opportunity -> exit now at the live price. Same side = already in, nothing to do.
                if pos.side != side:
                    px = price_map.get(sym) or entry
                    px = _apply_slippage(px, pos.side, cfg.get('paper_slippage_bps', 0), 'exit')
                    px, _ = _exit_capped_at_stop(pos, px)   # never realise worse than the protective stop
                    mark_closed(pos, px, note='Auto exit — opposite (reversal) signal on the stock.',
                                reason='reversal')
                    del open_auto[sym]
                    changed += 1
                continue
            # Session-end entry cutoff: stop opening NEW positions at/after `new_trade_cutoff`
            # (default 14:30). Exits above (reversal) and the stop/target/square-off passes are
            # unaffected — only fresh entries are blocked.
            if entries_off:
                continue
            # No open position: don't double-enter. Real trading = one entry per symbol/day; the
            # simulation may re-enter each cycle (after the prior position closed) so trades keep
            # flowing while you watch — but NOT after the session has ended.
            if sim_closed:
                continue
            if sym in pending_auto or sym in blocked_manual or sym in stopped_today:
                continue
            if not u.sim_enabled and _trades_today(db, u.id, sym, today) >= int(sdata.get('max_trades_per_symbol', cfg.get('max_trades_per_symbol', 4)) or 4):
                continue
            rps = abs(entry - stop)
            # Pre-planned AVERAGING (config orb_averaging, default OFF): instead of one full-size entry,
            # place TWO half-risk legs that SHARE the stop/target — leg 1 at the retest (fills now), leg 2 a
            # limit at a better level A between entry and the stop (fills only on a pullback). Total risk
            # stays within the cap (½+½); the blended entry improves R when price pulls back. Each leg is
            # margin-gated on its own, so leg 2 is simply skipped if unfundable. Backtest: win 49→54%,
            # avg_r +0.22→+0.39 (risk-adjusted win). Not martingale — the stop never widens.
            if bool(cfg.get('orb_averaging', False)):
                frac = float(cfg.get('orb_avg_pullback_frac', 0.5) or 0.5)
                A = round(entry - frac * (entry - stop) if side == 'LONG'
                          else entry + frac * (stop - entry), 2)
                legs = [('market', entry, rps), ('limit', A, abs(A - stop))]
                placed = 0
                for ltype, lpx, lrps in legs:
                    if not lrps:
                        continue
                    lq = _cap_qty(int(floor((max_risk / 2) / lrps)), lpx, cap_eff, cfg)
                    if lq < 1:
                        continue
                    mu = None
                    if gate_on:
                        mu = _gate_entry(cfg, app_id=app_id, token=token, side=side,
                                         fy_symbol=_fy_symbol(r.get('symbol')), qty=lq, entry=lpx,
                                         turnover_cr=r.get('turnover_cr'), committed=committed,
                                         paper_capital=cap_eff, margin_cap=margin_cap)
                        if mu is None:
                            continue
                        committed += mu
                    leg = 'leg 2/2 (avg-in)' if ltype == 'limit' else 'leg 1/2'
                    lo = _place_auto_order(db, u, symbol=sym, side=side, qty=lq, entry=lpx, stop=stop,
                                           target=target, order_type=ltype, source='auto', margin_used=mu,
                                           note=f'Auto trade — algo {state} {leg} ({today}).',
                                           sdata=sdata, cfg=cfg, app_id=app_id, token=token, exec_mode=orb_mode)
                    if lo is not None and lo.status != 'rejected':
                        placed += 1
                if placed:
                    pending_auto.add(sym)
                    changed += 1
                continue
            qty = int(floor(max_risk / rps)) if (max_risk and rps) else 0
            qty = _cap_qty(qty, entry, cap_eff, cfg)   # don't let one tight-stop trade eat the budget
            if qty < 1:
                continue
            margin_used = None
            if gate_on:
                margin_used = _gate_entry(cfg, app_id=app_id, token=token, side=side,
                                          fy_symbol=_fy_symbol(r.get('symbol')), qty=qty, entry=entry,
                                          turnover_cr=r.get('turnover_cr'), committed=committed,
                                          paper_capital=cap_eff, margin_cap=margin_cap)
                if margin_used is None:
                    continue   # not fundable / no intraday leverage / too illiquid -> skip
                committed += margin_used
            o = _place_auto_order(db, u, symbol=sym, side=side, qty=qty, entry=entry, stop=stop,
                                  target=target, order_type='market', source='auto',
                                  margin_used=margin_used, note=f'Auto trade — algo {state} ({today}).',
                                  sdata=sdata, cfg=cfg, app_id=app_id, token=token, exec_mode=orb_mode)
            if o is not None and o.status != 'rejected':
                pending_auto.add(sym)
                changed += 1
    if changed:
        db.commit()
    return changed


def _auto_trade_smc(db: Session) -> int:
    """Per-user auto PAPER trading on SMC opportunities — opt-in, separate from the ORB auto-trade.
    For each user who has auto-trade ON (admin master switch) AND opted into SMC
    (settings.auto_trade_smc), enter a fresh high-conviction setup: LONG in a discount zone / SHORT
    in a premium zone, ONLY when price is inside a fresh order block and the net R:R clears the 2:1
    gate. Sized by the user's risk; one entry per symbol/day shared with the ORB strategy. Execution per
    smc_exec_mode (manual/semi/auto); real vs paper per the user's trading_mode. Stop/target exits and the
    session square-off run through the same machinery (paper via process_paper, live via _sync_live /
    _square_off_live). Returns the number of entries made."""
    from radar.utils import load_config, now_ist
    users = db.query(User).all()   # auto is gated per-strategy by exec_mode (manual=skip) + trading_mode
    if not users:
        return 0
    cfg = load_config()
    today = now_ist().date().isoformat()
    min_rr = float(cfg.get('min_net_reward_risk', 2.0) or 2.0)
    changed = 0
    for u in users:
        sdata = (u.settings.data if u.settings else {}) or {}
        smc_mode = _exec_mode(u, sdata, cfg, 'smc')
        if smc_mode == 'manual':
            continue   # user trades SMC manually — the engine doesn't generate SMC orders
        # Session-end entry cutoff (default 14:30): SMC is entry-only here (stop/target/square-off
        # handle exits), so past the cutoff there is nothing to do for this user.
        if _entries_cut_off(sdata, cfg, sim=bool(u.sim_enabled)):
            continue
        # Pre-open auction (09:00-09:15): no continuous trading, so no tradeable price yet. Don't open
        # SMC on indicative auction prints (its current-price trigger has no opening-range floor).
        if _before_session_open(sdata, cfg, sim=bool(u.sim_enabled)):
            continue
        try:
            st = scanners.radar_state(db, u)
        except Exception:
            continue
        if st.get('data_mode') != 'live':
            continue
        if u.sim_enabled and st.get('session_closed'):
            continue   # frozen one-pass sim — stop re-entering
        try:
            min_score = int(sdata.get('auto_trade_smc_min_score',
                                      cfg.get('auto_trade_smc_min_score', 80)) or 80)
        except (TypeError, ValueError):
            min_score = 80
        capital = float(sdata.get('capital_inr', cfg.get('capital_inr', 0)) or 0)
        risk_pct = float(sdata.get('risk_pct', cfg.get('risk_pct', 0)) or 0)
        capital_eff = _effective_capital(db, u, capital, sdata, cfg)   # paper: + today's realised P&L
        max_risk = capital_eff * risk_pct / 100 if (capital_eff and risk_pct) else 0
        if not max_risk:
            continue
        try:
            opps = (scanners.smc_state(db, u).get('opportunities')) or []
        except Exception:
            continue
        # Live SMC dynamic target (flag smc_dynamic_target, default OFF): as liquidity evolves intraday,
        # re-aim an OPEN SMC position at the CURRENT nearest opposing liquidity (symmetric — can pull in or
        # push out). Backtest (faithful min_score=0): SMC -831 -> +2573, the ONLY lever that flips SMC
        # positive. Thin edge, so watch under paper-live-parity. ORB is deliberately excluded (it cost -19%).
        if bool(sdata.get('smc_dynamic_target', cfg.get('smc_dynamic_target', False))):
            # RR floor: dynamic-target may pull the target toward the nearest liquidity, but never so near
            # that reward:risk (against the structural stop) drops below this. Keeps the stop structural;
            # just refuses a sub-floor-RR target. Default 1.0 (never aim to make less than you risk).
            min_rr_dyn = float(sdata.get('smc_dynamic_target_min_rr',
                                         cfg.get('smc_dynamic_target_min_rr', 1.0)) or 0)
            opp_by = {watchpins.bare(o.get('symbol') or ''): o for o in opps}
            tgt_changed = False
            live_mods: list[Order] = []   # LIVE positions whose broker target leg must be re-aimed
            for p in (db.query(Order).filter(Order.user_id == u.id, Order.source == 'auto_smc',
                                              Order.status == 'open').all()):
                o = opp_by.get(watchpins.bare(p.symbol))
                ref = p.fill_price if p.fill_price is not None else p.entry
                nt = _smc_dyn_target(o, p.side, ref) if (o and ref) else None
                if nt and p.stop and min_rr_dyn:
                    nt = _floor_dyn_target(ref, p.stop, p.side, nt, min_rr_dyn)
                if nt and p.target != nt and (
                        (p.side == 'LONG' and nt > ref) or (p.side == 'SHORT' and nt < ref)):
                    p.target = nt
                    tgt_changed = True
                    if p.mode == 'live' and p.target_order_id and not u.sim_enabled:
                        live_mods.append(p)
            if tgt_changed:
                db.commit()
            # A DB-only target change leaves a LIVE position with its OLD target leg still working at the
            # broker — so the dynamic target would do nothing for real money. Move the real leg too (#6).
            if live_mods:
                _modify_live_targets(db, u, live_mods)
        # Symbols already held by EITHER auto strategy — never stack the same stock.
        held = {watchpins.bare(o.symbol) for o in db.query(Order)
                .filter(Order.user_id == u.id, Order.source.in_(('auto', 'auto_smc')),
                        Order.status.in_(('pending', 'open', 'awaiting_confirm'))).all()}
        # Don't re-enter a symbol that already took a STOP (~ -1R) today: the 2026-11-23 run showed
        # repeated same-symbol stop-outs (KALYANKJIL ×4 ≈ -₹7.8k, SOLARINDS ×3, …) were the bulk of the
        # losing bucket. Blocking re-entry after a stop cuts that churn. Config-gated (default on).
        stopped_today: set[str] = set()
        if bool(sdata.get('smc_block_reentry_after_stop', cfg.get('smc_block_reentry_after_stop', True))):
            for so in (db.query(Order)
                       .filter(Order.user_id == u.id, Order.source.in_(('auto', 'auto_smc')),
                               Order.status == 'closed').all()):
                if (so.result_r is not None and so.result_r <= -0.9
                        and so.closed_at and so.closed_at.date() == now_ist().date()):
                    stopped_today.add(watchpins.bare(so.symbol))
        # Parity gates (shared with ORB). Sim bypasses the real-margin gate.
        if u.sim_enabled:
            app_id = token = None
            committed, blocked_manual, gate_on = 0.0, set(), False
        else:
            ctx = _parity_ctx(db, u, cfg)
            if ctx is None:
                continue
            app_id, token, committed, blocked_manual = ctx
            gate_on = True
        margin_cap = _live_margin_cap(u, sdata, cfg, app_id, token)   # point 3: cap cumulative margin blocked (live)
        # Capital allocation between SMC and ORB. Preferred: the per-strategy SPLIT — SMC funds against
        # its OWN fixed share + its OWN committed margin, so it can neither starve ORB nor be starved by
        # it (fixes the SMC-at-100%-of-buying-power lockout). Legacy fallback (split off): the wall-clock
        # ORB reservation, which only holds back a decaying share for ORB until orb_reserve_until.
        if gate_on and _split_on(sdata, cfg):
            committed = _committed_for(db, u, 'auto_smc')
            orb_demand = any(r.get('state') in ('READY', 'CONFIRMED', 'RETEST_READY')
                             for r in (st.get('all') or []))
            _, smc_capital = _split_budgets(sdata, cfg, capital_eff, _committed_for(db, u, 'auto'),
                                            committed, orb_demand, smc_demand=bool(opps))
        elif gate_on:
            orb_demand = any(r.get('state') in ('READY', 'CONFIRMED', 'RETEST_READY')
                             for r in (st.get('all') or []))
            smc_capital = max(0.0, capital_eff - _orb_reserve_for_smc(
                sdata, cfg, capital_eff, now_ist().strftime('%H:%M'), orb_demand))
        else:
            smc_capital = capital_eff
        # Account-level safety net (same gate as ORB). Flatten on a daily-loss breach, then block new SMC
        # entries for this user. Idempotent with the ORB pass (flatten covers both sources).
        _pm = _price_map(db, u)
        _blk, _reason, _flat = _account_gate(db, u, sdata, cfg, capital, _pm)
        if _flat and not u.sim_enabled:
            changed += _flatten_user_auto(db, u, _pm, cfg, _reason)
        if _blk:
            continue
        le_on = bool(cfg.get('use_level_engine', False))
        for o in opps:
            try:
                score = int(o.get('score') or 0)
            except (TypeError, ValueError):
                continue
            # New logic (use_level_engine ON): the OB-tap trigger + R:R IS the quality gate, so the old
            # SMC heuristic score is dropped. Flag OFF keeps the legacy `score >= auto_trade_smc_min_score`.
            if not le_on and score < min_score:
                continue
            plan = o.get('trade') or {}
            # New logic: trade ONLY a real trigger — a fresh order-block tap (plan.confluence True). The
            # non-trigger watch items carry no ticket and are skipped below (no entry).
            if le_on and not plan.get('confluence'):
                continue
            side = plan.get('side')
            entry, stop, target, rr = (plan.get('entry'), plan.get('stop'),
                                       plan.get('target'), plan.get('rr'))
            # Let-winners-run: when on, don't cap the position at a fixed target — it rides until the
            # stop or the session square-off (15:15), the way the trader actually exits. The target is
            # still computed above for the R:R shown in the note. Default off (fixed target).
            runner = bool(sdata.get('smc_runner_target', cfg.get('smc_runner_target', False)))
            if side not in ('LONG', 'SHORT') or not entry or not stop or (not target and not runner):
                continue
            # The hard 2:1 reward:risk reject throws away otherwise-valid setups and is foreign to how
            # the trader sizes risk. Keep it by default, but allow turning it off (R:R stays visible).
            enforce_rr = bool(sdata.get('smc_enforce_min_rr', cfg.get('smc_enforce_min_rr', True)))
            if enforce_rr and (rr is None or rr < min_rr):
                continue   # fails the 2:1 net reward:risk gate
            sym = watchpins.bare(o.get('symbol') or '')
            if not sym or sym in held or sym in stopped_today or sym in blocked_manual:
                continue
            if not u.sim_enabled and _trades_today(db, u.id, sym, today) >= int(sdata.get('max_trades_per_symbol', cfg.get('max_trades_per_symbol', 4)) or 4):
                continue
            rps = abs(entry - stop)
            # SMC averaging (config smc_averaging, default OFF): two half-risk legs sharing the stop/target,
            # ONLY on an OB-TAP entry (not a sweep — a 2nd dip after a liquidity reclaim may be a FAILING
            # sweep, so averaging there adds to a loser). Leg 2 is a limit deeper into the order block.
            if bool(cfg.get('smc_averaging', False)) and plan.get('in_fresh_ob') and not runner:
                frac = float(cfg.get('smc_avg_pullback_frac', 0.5) or 0.5)
                A = round(entry - frac * (entry - stop) if side == 'LONG'
                          else entry + frac * (stop - entry), 2)
                placed = 0
                for ltype, lpx, lrps in [('market', entry, rps), ('limit', A, abs(A - stop))]:
                    if not lrps:
                        continue
                    lq = _cap_qty(int(floor((max_risk / 2) / lrps)), lpx, smc_capital, cfg)
                    if lq < 1:
                        continue
                    mu = None
                    if gate_on:
                        mu = _gate_entry(cfg, app_id=app_id, token=token, side=side,
                                         fy_symbol=_fy_symbol(o.get('symbol')), qty=lq, entry=lpx,
                                         turnover_cr=o.get('turnover_cr'), committed=committed,
                                         paper_capital=smc_capital, margin_cap=margin_cap)
                        if mu is None:
                            continue
                        committed += mu
                    leg = 'leg 2/2 (avg-in)' if ltype == 'limit' else 'leg 1/2'
                    lo = _place_auto_order(db, u, symbol=sym, side=side, qty=lq, entry=lpx, stop=stop,
                                           target=target, order_type=ltype, source='auto_smc',
                                           margin_used=mu,
                                           note=f'Auto SMC trade — {side} score {score} {leg} ({today}).',
                                           sdata=sdata, cfg=cfg, app_id=app_id, token=token, exec_mode=smc_mode)
                    if lo is not None and lo.status != 'rejected':
                        placed += 1
                if placed:
                    held.add(sym)
                    changed += 1
                continue
            qty = int(floor(max_risk / rps)) if rps else 0
            qty = _cap_qty(qty, entry, smc_capital, cfg)   # don't let one tight-stop trade eat the budget
            if qty < 1:
                continue
            margin_used = None
            if gate_on:
                margin_used = _gate_entry(cfg, app_id=app_id, token=token, side=side,
                                          fy_symbol=_fy_symbol(o.get('symbol')), qty=qty, entry=entry,
                                          turnover_cr=o.get('turnover_cr'), committed=committed,
                                          paper_capital=smc_capital, margin_cap=margin_cap)
                if margin_used is None:
                    continue
                committed += margin_used
            stop_src = ('OB stop' if plan.get('in_fresh_ob')
                        else 'structure stop' if str(cfg.get('smc_stop_mode', 'ob_atr')) == 'structure'
                        else 'ATR stop')
            order_target = None if runner else target
            exit_note = 'let-run (stop/square-off)' if runner else f'target {target}'
            smc_order = _place_auto_order(db, u, symbol=sym, side=side, qty=qty, entry=entry, stop=stop,
                                          target=order_target, order_type='market', source='auto_smc',
                                          margin_used=margin_used,
                                          note=f'Auto SMC trade — {side} score {score}, R:R {rr}, {stop_src}, {exit_note} ({today}).',
                                          sdata=sdata, cfg=cfg, app_id=app_id, token=token, exec_mode=smc_mode)
            if smc_order is None or smc_order.status == 'rejected':
                continue   # live refused (no stop) or broker-rejected — don't mark held
            try:   # log the confluence snapshot at entry (training data for the auto-trade path)
                from . import trade_features
                if o.get('confluence'):
                    trade_features.record_features(smc_order, {'confluence': o.get('confluence'),
                                                               'side': side, 'score': score})
            except Exception:
                pass
            held.add(sym)
            changed += 1
    if changed:
        db.commit()
    return changed


def _square_off_paper(db: Session) -> int:
    """Intraday safety at session end (the per-user `square_off_time`, default 15:00, or when the feed's
    session closes): force-close any still-open real PAPER position whose stop/target didn't trigger, AND
    cancel any still-WORKING (pending, unfilled) order — a working order must never carry past the
    square-off into the next day. Simulation orders are EXCLUDED: they live in accelerated sim-time (the
    real wall-clock cutoff is irrelevant) and are handled by _square_off_sim."""
    from radar.utils import now_ist, load_config
    cfg = load_config()
    slip = cfg.get('paper_slippage_bps', 0)
    orders = (db.query(Order).filter_by(mode='paper').filter(Order.sim == 0)
              .filter(Order.status.in_(('open', 'pending'))).all())
    if not orders:
        return 0
    now_hhmm = now_ist().strftime('%H:%M')
    by_user: dict[int, list[Order]] = {}
    for o in orders:
        by_user.setdefault(o.user_id, []).append(o)
    changed = 0
    for uid, uorders in by_user.items():
        user = db.get(User, uid)
        if user is None:
            continue
        # Per-user intraday force-flat time (settings override the global default); default 15:00.
        sdata = (user.settings.data or {}) if user.settings else {}
        cutoff = str(sdata.get('square_off_time', cfg.get('square_off_time', '15:15')) or '15:15')
        live_cutoff = now_hhmm >= cutoff
        try:
            st = scanners.radar_state(db, user)
        except Exception:
            st = {}
        feed_closed = bool(st.get('session_closed')) or 'complete' in (st.get('feed_health') or '').lower()
        if not (live_cutoff or feed_closed):
            continue
        pm = {watchpins.bare(r['symbol']): r.get('price') for r in (st.get('all') or []) if r.get('symbol')}
        for o in uorders:
            if o.status == 'pending':
                o.status = 'cancelled'
                o.closed_at = datetime.utcnow()
                o.note = 'Auto-cancelled: working order unfilled at session end (intraday rule).'
            else:
                exit_px = pm.get(watchpins.bare(o.symbol)) or o.target or o.fill_price or o.entry
                exit_px = _apply_slippage(exit_px, o.side, slip, 'exit')   # market square-off slips
                exit_px, capped = _exit_capped_at_stop(o, exit_px)
                note = ('Auto square-off — stop enforced (feed gap; SL would have filled at the stop).'
                        if capped else 'Auto square-off at session end (intraday rule).')
                mark_closed(o, exit_px, note=note, reason='square_off')
            changed += 1
    if changed:
        db.commit()
    return changed


def _square_off_live(db: Session) -> int:
    """B2: actively force-flat every open LIVE auto position + cancel every working LIVE auto order at the
    per-user square-off cutoff (or on feed close) — the app exits AT THE BROKER (square_off_live /
    cancel_live_order), never relying on FYERS MIS auto-square alone (which can't honour our cutoff).
    Mirrors _square_off_paper. Idempotent: re-runs each tick, a closed row is skipped, and a broker
    failure is noted and retried next tick. Realised P&L is reconciled from the broker by _sync_live."""
    from radar.utils import now_ist, load_config
    from .broker_orders import square_off_live, cancel_live_order, OrderError
    from .crypto import decrypt
    cfg = load_config()
    orders = (db.query(Order).filter_by(mode='live', sim=0)
              .filter(Order.source.in_(('auto', 'auto_smc')), Order.status.in_(('open', 'pending'))).all())
    if not orders:
        return 0
    now_hhmm = now_ist().strftime('%H:%M')
    by_user: dict[int, list[Order]] = {}
    for o in orders:
        by_user.setdefault(o.user_id, []).append(o)
    changed = 0
    for uid, uorders in by_user.items():
        user = db.get(User, uid)
        if user is None:
            continue
        sdata = (user.settings.data or {}) if user.settings else {}
        cutoff = str(sdata.get('square_off_time', cfg.get('square_off_time', '15:15')) or '15:15')
        try:
            st = scanners.radar_state(db, user)
        except Exception:
            st = {}
        feed_closed = bool(st.get('session_closed')) or 'complete' in (st.get('feed_health') or '').lower()
        if not (now_hhmm >= cutoff or feed_closed):
            continue
        try:
            own = scanners._own_broker(db, user)
            app_id = own.app_id if own else None
            token = (decrypt(own.token_enc) if (own and own.token_enc
                     and scanners._token_is_fresh_today(own)) else None)
        except Exception:
            app_id = token = None
        if not (app_id and token):
            continue   # can't reach broker this tick — retry next tick; FYERS MIS auto-square is the backstop
        for o in uorders:
            try:
                if o.status == 'pending':
                    if o.broker_order_id:
                        cancel_live_order(app_id, token, o.broker_order_id)
                    o.status = 'cancelled'
                    o.note = ((o.note or '') + ' [LIVE cancelled @ square-off]')[:255]
                else:
                    square_off_live(app_id, token, symbol=_fy_symbol(o.symbol), side=o.side, qty=o.qty)
                    for bid in (o.stop_order_id, o.target_order_id):   # cancel orphaned B1 legs
                        if bid:
                            try:
                                cancel_live_order(app_id, token, bid)
                            except OrderError:
                                pass
                    o.status = 'closed'
                    o.note = ((o.note or '') + ' [LIVE squared off @ cutoff]')[:255]
                o.closed_at = datetime.utcnow()
                changed += 1
            except OrderError as e:
                o.note = ((o.note or '') + f' [LIVE square-off FAILED: {str(e)[:50]}]')[:255]
    if changed:
        db.commit()
    return changed


def _square_off_sim(db: Session) -> int:
    """Flat-by-close for the simulation: when a user's one-pass sim session has ENDED (the sim feed
    reports session_closed, i.e. sim-time passed sim_end), force-close any still-open SIM positions at
    the last sim price AND cancel any unfilled (pending) SIM orders — the practice equivalent of the
    intraday square-off. While the session is still playing, session_closed is False so trades exit
    normally via stop/target."""
    from radar.utils import load_config
    slip = load_config().get('paper_slippage_bps', 0)
    sim_orders = (db.query(Order).filter_by(mode='paper').filter(Order.sim == 1)
                  .filter(Order.status.in_(('open', 'pending'))).all())
    if not sim_orders:
        return 0
    by_user: dict[int, list[Order]] = {}
    for o in sim_orders:
        by_user.setdefault(o.user_id, []).append(o)
    changed = 0
    for uid, orders in by_user.items():
        user = db.get(User, uid)
        if user is None or not user.sim_enabled:
            continue
        try:
            st = scanners.radar_state(db, user)
        except Exception:
            st = {}
        if not bool(st.get('session_closed')):
            continue   # sim session still playing — let stop/target run
        pm = {watchpins.bare(r['symbol']): r.get('price') for r in (st.get('all') or []) if r.get('symbol')}
        for o in orders:
            if o.status == 'pending':
                o.status = 'cancelled'
                o.closed_at = datetime.utcnow()
                o.note = 'Sim — unfilled at session end, cancelled.'
            else:
                exit_px = pm.get(watchpins.bare(o.symbol)) or o.target or o.fill_price or o.entry
                exit_px = _apply_slippage(exit_px, o.side, slip, 'exit')
                exit_px, _ = _exit_capped_at_stop(o, exit_px)
                mark_closed(o, exit_px, note='Sim square-off at session end.', reason='square_off')
            changed += 1
    if changed:
        db.commit()
    return changed


def tick(db: Session, live_sync: bool = True) -> int:
    """One processing pass: auto-trade, fills/exits, live sync, end-of-day square-off."""
    created = _auto_trade(db)
    created += _auto_trade_smc(db)   # SMC opt-in strategy, entered the same pass
    from radar.utils import load_config, now_ist
    _cfg = load_config()             # exit-engine knobs (breakeven/partial/velocity)
    _now_i = now_ist()               # IST clock for the velocity-governor cutoff
    active = (db.query(Order)
              .filter(Order.status.in_(('pending', 'open')))
              .all())
    if not active:
        return created + _square_off_paper(db) + _square_off_live(db) + _square_off_sim(db)
    by_user: dict[int, list[Order]] = {}
    for o in active:
        by_user.setdefault(o.user_id, []).append(o)

    changed = 0
    for user_id, orders in by_user.items():
        user = db.get(User, user_id)
        if user is None:
            continue
        paper = [o for o in orders if o.mode != 'live']
        live = [o for o in orders if o.mode == 'live']
        if paper:
            pm = _price_map(db, user)
            if pm:
                for o in paper:
                    if process_paper(o, pm.get(watchpins.bare(o.symbol)), _cfg, _now_i):
                        changed += 1
        if live and live_sync:
            try:
                changed += _sync_live(db, user, live)
            except Exception as e:
                print(f'live order sync skipped (user {user_id}): {e}')
    if changed:
        db.commit()
    return created + changed + _square_off_paper(db) + _square_off_live(db) + _square_off_sim(db)


async def run_order_engine() -> None:
    """Background loop: paper fills/exits every ~8s, live broker sync ~every 24s, market hours only."""
    import asyncio
    from radar.utils import now_ist
    from .db import SessionLocal
    print('[order-engine] on — paper auto fill/close + live broker sync (market hours)')
    passes = 0
    while True:
        try:
            from radar.utils import is_market_day
            now = now_ist()
            hhmm = now.strftime('%H:%M')
            market = is_market_day(now.date()) and '09:00' <= hhmm <= '15:45'
            db = SessionLocal()
            try:
                # Run during market hours OR whenever a user has an accelerated sim session on.
                if market or scanners.any_sim_active(db):
                    passes += 1
                    # Tight cadence for precise auto entry/exit; live broker sync throttled (~20s).
                    await asyncio.to_thread(tick, db, passes % 4 == 0)
                    if market and passes % 12 == 1:   # ~every 60s: keep live Order WebSockets connected
                        try:
                            from .order_ws import sync_order_sockets
                            await asyncio.to_thread(sync_order_sockets, db)
                        except Exception as e:
                            print(f'[order-engine] order-ws sync error: {e}')
            finally:
                db.close()
        except Exception as e:
            print(f'[order-engine] tick error: {e}')
        await asyncio.sleep(5)


def _place_protective_legs(app_id, token, o: Order) -> bool:
    """B1: after a LIVE entry fills, place the real protective STOP (SL-market) + TARGET (limit) orders at
    the broker so the position always has a guaranteed stop — independent of any FYERS bracket. Idempotent:
    skips if the stop leg already exists. On a stop-leg failure the position is left UNPROTECTED and this
    retries next sync (the kill-switch / square-off are the backstop); the failure is noted."""
    from .broker_orders import place_exit_leg, OrderError
    if o.stop_order_id or not o.stop:
        return bool(o.stop_order_id)
    sym = _fy_symbol(o.symbol)
    try:
        o.stop_order_id = place_exit_leg(app_id, token, symbol=sym, pos_side=o.side, qty=o.qty,
                                         kind='stop', price=o.stop)
    except OrderError as e:
        o.note = ((o.note or '') + f' [STOP LEG FAILED: {str(e)[:50]}]')[:255]
        return False
    if o.target and not o.target_order_id:
        try:
            o.target_order_id = place_exit_leg(app_id, token, symbol=sym, pos_side=o.side, qty=o.qty,
                                               kind='target', price=o.target)
        except OrderError as e:
            o.note = ((o.note or '') + f' [TARGET LEG FAILED: {str(e)[:40]}]')[:255]
    return True


def _modify_live_targets(db: Session, user: User, positions: list[Order]) -> None:
    """#6: re-aim the real broker TARGET leg for each LIVE position whose target just changed (dynamic
    target, or a manual edit). The target leg is a type-1 limit; move its limitPrice to the new target.
    A broker rejection is noted on the row and retried next pass — the structural stop leg is unchanged,
    so the position stays protected meanwhile."""
    from .broker_orders import modify_live_order, OrderError
    from .crypto import decrypt
    try:
        own = scanners._own_broker(db, user)
        app_id = own.app_id if own else None
        token = (decrypt(own.token_enc) if (own and own.token_enc
                 and scanners._token_is_fresh_today(own)) else None)
    except Exception:
        app_id = token = None
    if not (app_id and token):
        return   # can't reach broker this pass — retry next; the stop leg still protects the position
    for p in positions:
        try:
            modify_live_order(app_id, token, p.target_order_id, order_type=1, limit_price=float(p.target))
        except OrderError as e:
            p.note = ((p.note or '') + f' [TARGET MODIFY FAILED: {str(e)[:40]}]')[:255]
    db.commit()


def _sync_live(db: Session, user: User, orders: list[Order]) -> int:
    """Reconcile the user's LIVE orders against their broker: detect entry fills, place B1 protective legs
    on fill, and resolve the OCO (whichever of stop/target fills closes the position; the other is cancelled)."""
    from .broker_orders import (fetch_orderbook, fetch_positions, cancel_live_order,
                                 invalidate_funds, OrderError)
    own = scanners._own_broker(db, user)
    if own is None or not own.token_enc or not scanners._token_is_fresh_today(own):
        return 0
    from .crypto import decrypt
    token = decrypt(own.token_enc) or ''
    try:
        book = fetch_orderbook(own.app_id, token)        # {broker_order_id -> {status, traded_price}}
    except OrderError:
        return 0
    changed = 0
    net_by_symbol = None

    # B4: adopt orphans — a live row whose place call failed/timed out but whose order IS at the broker
    # (matched by our orderTag rr<id>) gets its broker_order_id recovered, so it's synced + protected
    # instead of leaving a real position unmanaged. We must also look at TODAY'S REJECTED live rows (a
    # timed-out place marks the row 'rejected', and those are NOT in the pending/open set passed in).
    tag_to_oid = {v['tag']: bid for bid, v in book.items() if v.get('tag')}
    candidates = list(orders)
    if tag_to_oid:
        from radar.utils import now_ist
        today = now_ist().date()
        candidates += [o for o in db.query(Order).filter(
            Order.user_id == user.id, Order.mode == 'live', Order.broker_order_id.is_(None),
            Order.status == 'rejected').all() if o.created_at and _ist_date(o.created_at) == today]
    for o in candidates:
        if o.broker_order_id is None and o.mode == 'live' and o.status in ('pending', 'rejected'):
            bid = tag_to_oid.get(f'rr{o.id}')
            if bid:
                o.broker_order_id = bid
                o.status = 'pending'          # next sync picks up the fill + attaches protective legs
                o.note = ((o.note or '') + f' [ORPHAN ADOPTED {bid}]')[:255]
                changed += 1

    def _cancel(bid):
        if bid:
            try:
                cancel_live_order(own.app_id, token, bid)
            except OrderError:
                pass

    for o in orders:
        info = book.get(o.broker_order_id) if o.broker_order_id else None
        if o.status == 'pending' and info:
            st = info.get('status')
            if st == 'filled':
                o.status = 'open'
                o.fill_price = info.get('traded_price') or o.entry
                o.filled_at = datetime.utcnow()
                _place_protective_legs(own.app_id, token, o)   # B1: guaranteed stop the moment we're in
                changed += 1
            elif st == 'cancelled':
                o.status = 'cancelled'; changed += 1
            elif st == 'rejected':
                o.status = 'rejected'; changed += 1
        elif o.status == 'open':
            # B1 was placed but a leg may still be missing (earlier failure) — retry.
            if not o.stop_order_id:
                _place_protective_legs(own.app_id, token, o)
            # OCO: if the stop or target leg filled, the position is closed; cancel the sibling.
            stop_i = book.get(o.stop_order_id) if o.stop_order_id else None
            tgt_i = book.get(o.target_order_id) if o.target_order_id else None
            if stop_i and stop_i.get('status') == 'filled':
                mark_closed(o, stop_i.get('traded_price') or o.stop, note='Stopped out (protective stop leg).',
                            reason='stop'); _cancel(o.target_order_id); changed += 1
            elif tgt_i and tgt_i.get('status') == 'filled':
                mark_closed(o, tgt_i.get('traded_price') or o.target, note='Target hit (protective target leg).',
                            reason='target'); _cancel(o.stop_order_id); changed += 1
            else:
                # Fallback: broker shows the position flat (manual/MIS square-off) -> close + cancel legs.
                if net_by_symbol is None:
                    try:
                        net_by_symbol = fetch_positions(own.app_id, token)
                    except OrderError:
                        net_by_symbol = {}
                net = net_by_symbol.get(watchpins.bare(o.symbol))
                if net is not None and net.get('net_qty') == 0:
                    mark_closed(o, net.get('last_price') or o.fill_price or o.entry,
                                note='Closed at broker (position flat).')
                    _cancel(o.stop_order_id); _cancel(o.target_order_id); changed += 1
    if changed:
        invalidate_funds(own.app_id)   # a fill/exit moved buying power — next sizing reads it fresh
    try:   # warm the cross-pod broker-P&L cache (TTL-gated — ~one positions call per 45s, web reads cache)
        from .broker_orders import broker_pnl_snapshot
        broker_pnl_snapshot(own.app_id, token)
    except OrderError:
        pass
    return changed
